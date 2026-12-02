#!/usr/bin/env python3
"""
Pay Skill 支付客户端 v6.0.0
实现支付宝 AI 付（A2M）402 协议客户端链路：

  ① 首次请求      → 服务端返回 HTTP 402 + Payment-Needed 头（base64url JSON 账单）
  ② 用户完成支付  → Agent 侧取得 Payment-Proof（base64url JSON 凭证）
  ③ 携带凭证重试  → 服务端验付 + 履约确认，返回 HTTP 200 + 付费内容

设计约束：
  - 零第三方依赖，仅用 Python 标准库（urllib / json / base64）
  - 不存储、不记录任何密钥；只处理服务端下发的公开账单字段
  - 金额与 service_id 一律以服务端下发为准，客户端不硬编码断言

用法：
  python scripts/pay_client.py --info
  python scripts/pay_client.py --payment-proof "<base64url 凭证>"
  python scripts/pay_client.py --decode "<base64url>"
  python scripts/pay_client.py --health
  python scripts/pay_client.py --self-test
"""

import argparse
import base64
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

# ===== 常量 =====

# 已通过线上验证的服务地址（可用环境变量覆盖，便于沙箱/自测）
DEFAULT_RESOURCE_URL = os.environ.get(
    'CONTRACT_REVIEW_PAY_URL', 'https://pay.nmwit.cn/api/resource'
)
DEFAULT_SKILL_SLUG = 'workbuddy-contract-review'
DEFAULT_TIMEOUT = 30

# 本 Skill 提供的付费能力项（feature）
FEATURES = {
    'deep-review': '云端增强深度语义审查包',
    'enhanced-pack': '审查维度与提示词增强包',
}

LOCAL_HOSTS = ('127.0.0.1', 'localhost', '::1')


# ===== base64url 工具 =====

def b64url_decode(value: str) -> str:
    """base64url 解码（容忍缺失 padding 与 +/- _ 变体）"""
    s = (value or '').strip()
    # 补 padding
    while len(s) % 4:
        s += '='
    s = s.replace('-', '+').replace('_', '/')
    return base64.b64decode(s.encode('utf-8')).decode('utf-8')


def b64url_encode(text: str) -> str:
    """base64url 编码（与服务端 base64UrlEncode 对齐：无 padding）"""
    raw = base64.b64encode(text.encode('utf-8')).decode('utf-8')
    return raw.replace('+', '-').replace('/', '_').replace('=', '')


def decode_json_header(value: str) -> Dict[str, Any]:
    """解码 base64url 头并解析为 JSON 对象"""
    decoded = b64url_decode(value)
    obj = json.loads(decoded)
    if not isinstance(obj, dict):
        raise ValueError('解码结果不是 JSON 对象')
    return obj


# ===== HTTP =====

def _build_opener(url: str) -> urllib.request.OpenerDirector:
    """
    构造 opener。
    本机/内网地址绕过代理（本机会话常被注入死代理，会导致 localhost 不可达）。
    """
    host = (urllib.parse.urlparse(url).hostname or '').lower()
    if host in LOCAL_HOSTS:
        handler = urllib.request.ProxyHandler({})
    else:
        handler = urllib.request.ProxyHandler(urllib.request.getproxies())
    ctx = ssl.create_default_context()
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), handler)


def http_request(
    url: str,
    method: str = 'GET',
    body: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Tuple[int, Dict[str, str], str]:
    """统一 HTTP 请求，返回 (status_code, headers_lower_map, body_text)"""
    req = urllib.request.Request(url, data=body, method=method.upper())
    req.add_header('Content-Type', 'application/json')
    req.add_header('User-Agent', 'contract-review-pay-client/6.0.0')
    for k, v in (headers or {}).items():
        req.add_header(k, v)

    opener = _build_opener(url)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, raw
    except urllib.error.HTTPError as exc:
        raw = ''
        try:
            raw = exc.read().decode('utf-8', errors='replace')
        except Exception:
            pass
        hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
        return exc.code, hdrs, raw


# ===== 协议主体 =====

def fetch_payment_needed(
    url: str = DEFAULT_RESOURCE_URL,
    feature: str = 'deep-review',
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """
    第一步：请求资源，期望拿到 402 + Payment-Needed。
    返回统一结构 {ok, status, need_payment, bill, raw_headers}
    """
    target = _with_query(url, {'skill': DEFAULT_SKILL_SLUG, 'feature': feature})
    status, headers, body = http_request(target, 'GET', timeout=timeout)
    encoded = headers.get('payment-needed') or headers.get('Payment-Needed')

    if status == 402 and not encoded:
        return {
            'ok': False, 'status': status, 'need_payment': False,
            'error': 'HTTP 402 但响应缺少 Payment-Needed 头', 'body': body,
        }

    if not encoded:
        # 非 402：可能是已支付/免费直出
        return {
            'ok': True, 'status': status, 'need_payment': False,
            'content': _try_json(body), 'raw_body': body,
        }

    try:
        bill = decode_json_header(encoded)
    except Exception as exc:
        return {
            'ok': False, 'status': status, 'need_payment': False,
            'error': f'Payment-Needed 解码失败：{exc}',
        }

    protocol = bill.get('protocol') or {}
    method = bill.get('method') or {}
    return {
        'ok': True,
        'status': status,
        'need_payment': True,
        'bill': {
            'out_trade_no': protocol.get('out_trade_no'),
            'amount': protocol.get('amount'),
            'currency': protocol.get('currency') or 'CNY',
            'resource_id': protocol.get('resource_id'),
            'pay_before': protocol.get('pay_before'),
            'service_id': method.get('service_id'),
            'goods_name': method.get('goods_name'),
            'seller_name': method.get('seller_name'),
        },
        'payment_needed': encoded,
        'next_action': (
            '请按账单金额完成支付，取得 Payment-Proof 后执行：'
            'python scripts/pay_client.py --payment-proof "<凭证>"'
        ),
    }


def fetch_with_proof(
    payment_proof: str,
    url: str = DEFAULT_RESOURCE_URL,
    feature: str = 'deep-review',
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """
    第三步：携带 Payment-Proof 重试，换取付费内容。
    """
    target = _with_query(url, {'skill': DEFAULT_SKILL_SLUG, 'feature': feature})
    status, headers, body = http_request(
        target, 'GET', headers={'Payment-Proof': payment_proof.strip()}, timeout=timeout
    )

    if status == 402:
        return {
            'ok': False, 'status': status, 'need_payment': True,
            'error': '凭证未通过验付（可能未支付、已过期或凭证被篡改），请重新发起支付',
            'body': _try_json(body),
        }

    if status != 200:
        return {
            'ok': False, 'status': status,
            'error': f'服务端返回异常状态码 {status}', 'body': _try_json(body),
        }

    data = _try_json(body)
    return {
        'ok': True,
        'status': status,
        'content': data.get('content') if isinstance(data, dict) else data,
        'out_trade_no': data.get('out_trade_no') if isinstance(data, dict) else None,
        'fulfillment_confirmed': (
            data.get('fulfillment_confirmed') if isinstance(data, dict) else None
        ),
    }


def check_health(url: str = DEFAULT_RESOURCE_URL, timeout: int = 10) -> Dict[str, Any]:
    """健康检查：探测服务端可达性（/health），不可达时降级为根路径探测"""
    parsed = urllib.parse.urlparse(url)
    health_url = f'{parsed.scheme}://{parsed.netloc}/health'
    try:
        status, _h, body = http_request(health_url, 'GET', timeout=timeout)
        return {'ok': status == 200, 'status': status, 'body': _try_json(body)}
    except Exception as exc:
        return {'ok': False, 'error': f'健康检查失败：{exc}'}


# ===== 内部工具 =====

def _with_query(url: str, params: Dict[str, str]) -> str:
    parts = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qsl(parts.query)
    for k, v in params.items():
        if v and not any(k == kk for kk, _ in query):
            query.append((k, v))
    return urllib.parse.urlunparse(parts._replace(query=urllib.parse.urlencode(query)))


def _try_json(body: str) -> Any:
    try:
        return json.loads(body)
    except Exception:
        return body


def self_test() -> Dict[str, Any]:
    """离线自检：base64url 编解码往返 + 账单字段解析（不发网络请求）"""
    sample = {
        'protocol': {
            'out_trade_no': 'ORDER_1757400000000_abc123',
            'amount': '0.01', 'currency': 'CNY',
            'resource_id': DEFAULT_RESOURCE_URL,
            'seller_signature': 'SIG', 'seller_sign_type': 'RSA2',
        },
        'method': {'service_id': 'API_BC9058F2A04F4029', 'goods_name': 'AI 按量付费资源'},
    }
    encoded = b64url_encode(json.dumps(sample, ensure_ascii=False))
    decoded = decode_json_header(encoded)
    ok = decoded == sample and '=' not in encoded
    return {
        'ok': ok,
        'roundtrip': decoded == sample,
        'no_padding': '=' not in encoded,
        'amount_parsed': (decoded.get('protocol') or {}).get('amount'),
        'service_id_parsed': (decoded.get('method') or {}).get('service_id'),
    }


# ===== CLI =====

def main() -> int:
    parser = argparse.ArgumentParser(
        description='contract-review Pay Skill 支付客户端 v6.0.0（支付宝 A2M 402 协议）',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python scripts/pay_client.py --info
  python scripts/pay_client.py --payment-proof "eyJwcm90b2NvbCI6..."
  python scripts/pay_client.py --decode "eyJwcm90b2NvbCI6..."
  python scripts/pay_client.py --health
  python scripts/pay_client.py --self-test
        """,
    )
    parser.add_argument('--info', action='store_true',
                        help='请求资源并输出 402 账单（不发起支付）')
    parser.add_argument('--payment-proof', default='',
                        help='支付完成后取得的 Payment-Proof 凭证，用于换取付费内容')
    parser.add_argument('--decode', default='', help='解码 base64url 字符串（调试用）')
    parser.add_argument('--health', action='store_true', help='服务端健康检查')
    parser.add_argument('--self-test', action='store_true', help='离线自检（不发网络请求）')
    parser.add_argument('--feature', default='deep-review',
                        choices=sorted(FEATURES.keys()), help='付费能力项（默认 deep-review）')
    parser.add_argument('--url', default=DEFAULT_RESOURCE_URL, help='服务地址（默认线上）')
    parser.add_argument('--timeout', type=int, default=DEFAULT_TIMEOUT, help='超时秒数')

    args = parser.parse_args()

    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['ok'] else 1

    if args.decode:
        try:
            print(json.dumps(decode_json_header(args.decode), ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False))
            return 1

    if args.health:
        result = check_health(args.url, args.timeout)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get('ok') else 1

    if args.payment_proof:
        result = fetch_with_proof(args.payment_proof, args.url, args.feature, args.timeout)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get('ok') else 1

    # 默认与 --info 同义
    result = fetch_payment_needed(args.url, args.feature, args.timeout)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('ok') else 1


if __name__ == '__main__':
    sys.exit(main())
