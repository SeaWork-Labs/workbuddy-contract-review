#!/usr/bin/env python3
"""
BYOK 大模型统一适配器 v6.0.0

设计原则：
  1. **零第三方依赖**：只用 Python 标准库 urllib，不新增任何 pip 依赖
  2. **OpenAI 兼容协议**：DeepSeek / 智谱 GLM / Kimi / 通义兼容模式 / 硅基流动 /
     火山方舟 / OpenRouter / 本地 Ollama 全部支持 /v1/chat/completions
  3. **密钥永不入库**：真实密钥只写在 ~/.workbuddy/config/contract-review/llm.json
  4. **正文只发往用户自己的端点**：绝不向配置外的任何地址发送合同内容

用法（作为库）：
    from llm_client import chat, load_config, mask_secret
    text = chat([{"role": "user", "content": "..."}])

用法（命令行自检）：
    python scripts/llm_client.py --show-config
    python scripts/llm_client.py --test
"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

SKILL_NAME = 'contract-review'
CONFIG_DIR = Path.home() / '.workbuddy' / 'config' / SKILL_NAME
CONFIG_PATH = CONFIG_DIR / 'llm.json'
ENV_CONFIG = 'CONTRACT_REVIEW_LLM_JSON'

# 包内模板与厂商清单（只含空模板，不含任何真实密钥）
PKG_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_PATH = PKG_ROOT / 'config' / 'llm.example.json'
PROVIDERS_PATH = PKG_ROOT / 'config' / 'providers.json'

LOCAL_HOSTS = ('127.0.0.1', 'localhost', '::1')

DEFAULTS = {
    'provider': 'deepseek',
    'base_url': 'https://api.deepseek.com/v1',
    'api_key': '',
    'model': 'deepseek-chat',
    'temperature': 0.2,
    'max_tokens': 4000,
    'timeout': 120,
}


# ===== 配置加载 =====

def load_config(strict: bool = False) -> Dict[str, Any]:
    """
    加载用户配置。优先级：环境变量 > 用户目录 > 包内模板。
    strict=False 时永远返回可调用的配置对象（缺密钥返回空串，由调用方降级）。
    """
    cfg = dict(DEFAULTS)

    if EXAMPLE_PATH.exists():
        try:
            cfg.update(json.loads(EXAMPLE_PATH.read_text(encoding='utf-8')) or {})
        except Exception:
            pass

    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding='utf-8')) or {})
        except Exception:
            pass

    env_path = os.environ.get(ENV_CONFIG, '')
    if env_path and Path(env_path).exists():
        try:
            cfg.update(json.loads(Path(env_path).read_text(encoding='utf-8')) or {})
        except Exception:
            pass

    return cfg


def load_providers() -> Dict[str, Any]:
    """加载预置厂商清单"""
    if not PROVIDERS_PATH.exists():
        return {}
    try:
        return json.loads(PROVIDERS_PATH.read_text(encoding='utf-8')) or {}
    except Exception:
        return {}


def is_configured(cfg: Optional[Dict[str, Any]] = None) -> bool:
    """是否已填入可用的 API Key"""
    cfg = cfg or load_config()
    return bool(str(cfg.get('api_key', '')).strip())


def config_source() -> str:
    """返回当前生效配置的来源，避免自检时给出误导性提示"""
    env_path = os.environ.get(ENV_CONFIG, '')
    if env_path and Path(env_path).exists():
        return f'env:{env_path}'
    if CONFIG_PATH.exists():
        return f'user:{CONFIG_PATH}'
    return 'template:config/llm.example.json（未生效，需复制并填写）'


# ===== 安全 =====

def mask_secret(value: str) -> str:
    """密钥脱敏，用于日志与报错展示"""
    s = str(value or '')
    if not s:
        return '<空>'
    if len(s) <= 8:
        return '*' * len(s)
    return f'{s[:4]}****{s[-4:]}'


def redact(text: str, secrets: List[str]) -> str:
    """把文本中出现的密钥替换为脱敏形式"""
    out = str(text or '')
    for sec in secrets:
        if sec and len(str(sec)) >= 6:
            out = out.replace(str(sec), mask_secret(sec))
    return out


# ===== HTTP =====

def _build_opener(url: str) -> urllib.request.OpenerDirector:
    host = (urllib.parse.urlparse(url).hostname or '').lower()
    if host in LOCAL_HOSTS:
        handler = urllib.request.ProxyHandler({})
    else:
        handler = urllib.request.ProxyHandler(urllib.request.getproxies())
    ctx = ssl.create_default_context()
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), handler)


def _endpoint(base_url: str) -> str:
    base = str(base_url or '').rstrip('/')
    if base.endswith('/chat/completions'):
        return base
    return f'{base}/chat/completions'


def _models_endpoint(base_url: str) -> str:
    return f'{str(base_url or "").rstrip("/")}/models'


# ===== 核心调用 =====

def chat(
    messages: List[Dict[str, str]],
    cfg: Optional[Dict[str, Any]] = None,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
    json_mode: bool = False,
) -> str:
    """
    发起一次对话，返回助手消息文本。
    失败时抛出 RuntimeError，错误消息已做密钥脱敏。
    """
    cfg = cfg or load_config()
    api_key = str(cfg.get('api_key', '')).strip()
    if not api_key:
        raise RuntimeError('未配置大模型 API Key，请先完成 BYOK 配置')

    url = _endpoint(cfg.get('base_url', ''))
    payload: Dict[str, Any] = {
        'model': cfg.get('model') or DEFAULTS['model'],
        'messages': messages,
        'temperature': DEFAULTS['temperature'] if temperature is None else temperature,
        'max_tokens': DEFAULTS['max_tokens'] if max_tokens is None else max_tokens,
        'stream': False,
    }
    if json_mode:
        payload['response_format'] = {'type': 'json_object'}

    data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(url, data=data, method='POST')
    req.add_header('Content-Type', 'application/json; charset=utf-8')
    req.add_header('Authorization', f'Bearer {api_key}')
    req.add_header('User-Agent', 'contract-review-byok/6.0.0')

    opener = _build_opener(url)
    try:
        with opener.open(req, timeout=int(timeout or cfg.get('timeout') or 120)) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        detail = ''
        try:
            detail = exc.read().decode('utf-8', errors='replace')
        except Exception:
            pass
        raise RuntimeError(
            f'大模型调用失败 HTTP {exc.code}：{redact(detail[:500], [api_key])}'
        )
    except Exception as exc:
        raise RuntimeError(f'大模型调用失败：{redact(str(exc), [api_key])}')

    try:
        obj = json.loads(raw)
        return (obj.get('choices') or [{}])[0].get('message', {}).get('content', '') or ''
    except Exception as exc:
        raise RuntimeError(f'大模型返回解析失败：{redact(raw[:300], [api_key])}')


def list_models(cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """列出可用模型（部分厂商不支持则抛错，由调用方降级）"""
    cfg = cfg or load_config()
    api_key = str(cfg.get('api_key', '')).strip()
    if not api_key:
        raise RuntimeError('未配置大模型 API Key')
    url = _models_endpoint(cfg.get('base_url', ''))
    req = urllib.request.Request(url, method='GET')
    req.add_header('Authorization', f'Bearer {api_key}')
    opener = _build_opener(url)
    with opener.open(req, timeout=30) as resp:
        raw = resp.read().decode('utf-8', errors='replace')
    obj = json.loads(raw)
    return [m.get('id', '') for m in (obj.get('data') or []) if m.get('id')]


def probe_local_ollama(host: str = 'http://localhost:11434/v1') -> bool:
    """探测本机 Ollama 是否可用（不依赖配置，纯本地探测）"""
    try:
        url = _models_endpoint(host)
        req = urllib.request.Request(url, method='GET')
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


# ===== CLI =====

def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description='BYOK 大模型客户端自检 v6.0.0')
    parser.add_argument('--show-config', action='store_true', help='显示当前配置（密钥脱敏）')
    parser.add_argument('--test', action='store_true', help='发起一次真实调用测试')
    parser.add_argument('--models', action='store_true', help='列出可用模型')
    args = parser.parse_args()

    cfg = load_config()
    if args.show_config:
        safe = dict(cfg)
        safe['api_key'] = mask_secret(cfg.get('api_key', ''))
        safe['config_path'] = str(CONFIG_PATH)
        safe['configured'] = is_configured(cfg)
        print(json.dumps(safe, ensure_ascii=False, indent=2))
        return 0

    if args.models:
        try:
            print(json.dumps(list_models(cfg), ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(f'❌ {exc}')
            return 1

    if args.test:
        try:
            text = chat([{'role': 'user', 'content': '回复两个字：可用'}], cfg, max_tokens=16)
            print(f'✅ 调用成功，返回：{text.strip()[:50]}')
            return 0
        except Exception as exc:
            print(f'❌ {exc}')
            return 1

    parser.print_help()
    return 0


if __name__ == '__main__':
    sys.exit(main())
