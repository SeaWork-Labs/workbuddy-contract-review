#!/usr/bin/env python3
"""
深度语义审查 v6.0.0 —— contract-review Pay Skill 招牌功能

工作流程：
  ① 文本提取      PDF / Word / 纯文本 / 直接传入
  ② 本地规则审查  复用 rule_engine（340 条规则），零成本、必定可用
  ③ 付费闸门      向已验证的服务端请求「深度审查增强包」
                  未支付 → 返回 402 账单，退出码 2（由 Agent 引导支付）
                  已支付 → 取得增强包（审查维度 + 提示词工程 + 判定权重）
  ④ 大模型深度审查 用**用户自带的大模型**（BYOK / 本机 Ollama）执行，
                  合同正文只发往用户自己配置的端点，我们不接触正文
  ⑤ 结果融合      规则风险 + 大模型风险去重合并，输出 Markdown 报告

**三级降级（死规则：绝不让用户走进死路）**：
  无支付 → 用内置基础包（6 维）继续跑，功能降级但可用
  无大模型 → 只输出规则审查 + 人工自检清单，明确提示如何获得 AI 审查
  都无     → 仍输出可用报告

退出码：0 成功 / 1 失败 / 2 需要支付（Agent 应引导支付后重试）

用法：
  python scripts/deep_review.py 合同.pdf
  python scripts/deep_review.py 合同.pdf --payment-proof "<凭证>"
  python scripts/deep_review.py 合同.pdf --no-pay          # 跳过付费，用内置基础包
  python scripts/deep_review.py 合同.pdf --no-llm          # 只做规则审查
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import pay_client  # noqa: E402
from llm_client import mask_secret  # noqa: E402

try:
    from llm_client import chat as llm_chat
except Exception:  # pragma: no cover
    llm_chat = None

try:
    from llm_router import resolve as resolve_route
except Exception:  # pragma: no cover
    resolve_route = None

SKILL_ROOT = SCRIPT_DIR.parent
BASIC_PACK_PATH = SKILL_ROOT / 'references' / 'payskill' / 'deep_review_basic_pack.json'

# 成本封顶：单次送入大模型的合同正文字符上限（约 50 页）
MAX_LLM_CHARS = 30000
MAX_TEXT_CHARS = 500000

DISCLAIMER = (
    '本审查结果由规则引擎与人工智能辅助生成，**不构成法律意见**，'
    '不能替代执业律师的专业判断。涉及重大权益的合同，请咨询具备相应资质的律师。'
)


# ===== 文本提取 =====

def load_text(file_path: str = '', text: str = '') -> str:
    """提取合同正文。优先复用 extract_text，失败时降级为直接读取。"""
    if text:
        return text[:MAX_TEXT_CHARS]

    if not file_path:
        raise ValueError('未提供合同文件路径或文本')

    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f'文件不存在：{file_path}')

    # PDF / Word / 图片：复用现有提取器
    if path.suffix.lower() in ('.pdf', '.docx', '.doc', '.png', '.jpg', '.jpeg'):
        try:
            from extract_text import TextExtractor
            result = TextExtractor().extract(str(path))
            if isinstance(result, dict):
                return str(result.get('text') or result.get('content') or '')[:MAX_TEXT_CHARS]
            return str(result)[:MAX_TEXT_CHARS]
        except Exception as exc:
            raise RuntimeError(
                f'文档解析失败（{exc}）。'
                f'若缺少解析依赖，可先转为纯文本后再审查：python scripts/deep_review.py 合同.txt'
            )

    for enc in ('utf-8', 'gbk', 'utf-8-sig'):
        try:
            return path.read_text(encoding=enc)[:MAX_TEXT_CHARS]
        except UnicodeDecodeError:
            continue
    raise RuntimeError('文本编码无法识别，请转换为 UTF-8 后重试')


# ===== 增强包 =====

def load_basic_pack() -> Dict[str, Any]:
    if BASIC_PACK_PATH.exists():
        try:
            return json.loads(BASIC_PACK_PATH.read_text(encoding='utf-8'))
        except Exception:
            pass
    return {
        'pack_version': '6.0.0',
        'pack_level': 'basic',
        'dimensions': [
            {'id': '主体资格', 'desc': '签约主体是否适格、是否有权签署'},
            {'id': '标的条款', 'desc': '标的、数量、质量、规格是否明确'},
            {'id': '价款支付', 'desc': '金额、币种、支付节点、发票与税务'},
            {'id': '履行交付', 'desc': '期限、地点、方式、验收标准'},
            {'id': '违约救济', 'desc': '违约责任、违约金合理性、解除权'},
            {'id': '争议解决', 'desc': '管辖、仲裁条款的有效性与可执行性'},
        ],
    }


def acquire_pack(args) -> Dict[str, Any]:
    """
    取得审查增强包。返回 (pack, bill_info)
    need_payment 时直接打印账单并退出（退出码 2）。
    """
    if args.no_pay:
        return load_basic_pack(), {'source': 'builtin', 'paid': False}

    if args.payment_proof:
        result = pay_client.fetch_with_proof(
            args.payment_proof, args.url, args.feature, args.timeout
        )
        if not result.get('ok'):
            # 验付失败：降级到内置包并明确告知，不阻断流程
            print(f"[提示] 验付未通过（{result.get('error')}），本次使用内置基础包。", file=sys.stderr)
            return load_basic_pack(), {'source': 'builtin', 'paid': False,
                                       'reason': result.get('error')}
        content = result.get('content')
        pack = _coerce_pack(content)
        if pack:
            return pack, {'source': 'server', 'paid': True,
                          'out_trade_no': result.get('out_trade_no')}
        return load_basic_pack(), {'source': 'builtin', 'paid': True}

    info = pay_client.fetch_payment_needed(args.url, args.feature, args.timeout)
    if info.get('need_payment'):
        print(json.dumps({
            'ok': False,
            'need_payment': True,
            'bill': info.get('bill'),
            'payment_needed': info.get('payment_needed'),
            'next_action': info.get('next_action'),
            'hint': '完成支付后执行：python scripts/deep_review.py <合同> --payment-proof "<凭证>"',
        }, ensure_ascii=False, indent=2))
        sys.exit(2)

    # 服务端未要求支付（异常但可能）：用内置包继续
    return load_basic_pack(), {'source': 'builtin', 'paid': False}


def _coerce_pack(content: Any) -> Optional[Dict[str, Any]]:
    """把服务端返回内容规范化为增强包结构"""
    if isinstance(content, dict):
        if 'dimensions' in content:
            return content
        for key in ('pack', 'data', 'result'):
            if isinstance(content.get(key), dict) and 'dimensions' in content[key]:
                return content[key]
        return None
    if isinstance(content, str):
        try:
            obj = json.loads(content)
            return _coerce_pack(obj)
        except Exception:
            return None
    return None


# ===== 规则审查 =====

def run_rule_engine(text: str, contract_type: str = '', industry: str = '') -> List[Dict[str, Any]]:
    try:
        from rule_engine import RuleEngine
        rules_path = SKILL_ROOT / 'references' / 'risk_rules.yaml'
        engine = RuleEngine(str(rules_path))
        items = engine.check_all(text, contract_type=contract_type, industry=industry)
        return [i.to_dict() if hasattr(i, 'to_dict') else dict(i) for i in items]
    except Exception as exc:
        print(f'[提示] 规则引擎不可用（{exc}），跳过本地规则审查。', file=sys.stderr)
        return []


# ===== 大模型深度审查 =====

def build_messages(text: str, pack: Dict[str, Any], role: str) -> List[Dict[str, str]]:
    dimensions = pack.get('dimensions') or []
    dim_text = '\n'.join(
        f"{i + 1}. 【{d.get('id')}】{d.get('desc', '')}" for i, d in enumerate(dimensions)
    )
    system = (
        '你是一位资深的中国执业律师，专精合同审查与风险管理。'
        f'请从【{role}】视角，按给定的审查维度对合同进行深度审查。\n'
        '要求：\n'
        '1. 只输出严格 JSON，不要任何解释性文字或 markdown 代码块\n'
        '2. 每个维度最多输出 3 条风险，没有风险的维度不要输出\n'
        '3. 风险必须引用合同原文片段（30 字以内），无原文支撑的推测不要输出\n'
        '4. severity 取值只能是：严重 / 中等 / 一般 / 提示\n'
        '5. 修改建议必须具体、可直接写入合同，禁止空泛表述\n'
        '6. 只做合规风险提示，绝不提供规避法律强制规定的方法\n\n'
        'JSON 结构：\n'
        '{"risks":[{"dimension":"维度ID","severity":"严重","title":"风险标题",'
        '"text_snippet":"原文片段","description":"风险描述","suggestion":"修改建议",'
        '"legal_basis":"法律依据","confidence":0.8}]}'
    )
    user = (
        f'审查维度：\n{dim_text}\n\n'
        f'合同正文（可能已截断）：\n{text[:MAX_LLM_CHARS]}'
    )
    return [
        {'role': 'system', 'content': system},
        {'role': 'user', 'content': user},
    ]


def run_llm_review(text: str, pack: Dict[str, Any], role: str) -> Dict[str, Any]:
    """返回 {ok, risks, mode, reason}"""
    if llm_chat is None or resolve_route is None:
        return {'ok': False, 'risks': [], 'mode': 'none', 'reason': '大模型模块不可用'}

    route = resolve_route()
    if route['mode'] == 'none':
        return {'ok': False, 'risks': [], 'mode': 'none', 'reason': route['reason']}

    try:
        raw = llm_chat(
            build_messages(text, pack, role),
            route['cfg'],
            max_tokens=int(route['cfg'].get('max_tokens') or 4000),
            json_mode=True,
        )
    except Exception as exc:
        return {'ok': False, 'risks': [], 'mode': route['mode'], 'reason': str(exc)[:300]}

    risks = _parse_llm_risks(raw)
    return {'ok': True, 'risks': risks, 'mode': route['mode'], 'reason': route['reason']}


def _parse_llm_risks(raw: str) -> List[Dict[str, Any]]:
    text = (raw or '').strip()
    if text.startswith('```'):
        text = text.strip('`').strip()
        if text.lower().startswith('json'):
            text = text[4:].strip()
    start, end = text.find('{'), text.rfind('}')
    if start >= 0 and end > start:
        text = text[start:end + 1]
    try:
        obj = json.loads(text)
    except Exception:
        return []
    risks = obj.get('risks') if isinstance(obj, dict) else None
    return risks if isinstance(risks, list) else []


# ===== 报告 =====

SEVERITY_ORDER = {'严重': 0, '中等': 1, '一般': 2, '提示': 3}

# 规则引擎输出的严重度为英文 key，统一归一化为中文展示
SEVERITY_MAP = {
    'critical': '严重', 'high': '严重', 'severe': '严重', '严重': '严重',
    'medium': '中等', 'mid': '中等', '中等': '中等', 'warning': '中等',
    'low': '一般', 'minor': '一般', '一般': '一般',
    'info': '提示', 'notice': '提示', '提示': '提示', 'hint': '提示',
}


def norm_severity(value: Any) -> str:
    return SEVERITY_MAP.get(str(value or '').strip().lower(), '提示')


def render_report(
    path_hint: str,
    rule_risks: List[Dict[str, Any]],
    llm: Dict[str, Any],
    pack: Dict[str, Any],
    bill: Dict[str, Any],
) -> str:
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    lines: List[str] = []
    lines.append('# 合同深度审查报告 v6.0.0\n')
    lines.append(f'- 生成时间：{now}')
    lines.append(f'- 合同来源：{path_hint}')
    lines.append(f"- 增强包：{pack.get('pack_level', 'basic')} v{pack.get('pack_version', '6.0.0')}"
                 f"（来源：{'服务端付费下发' if bill.get('source') == 'server' else '内置基础包'}）")
    lines.append(f"- 算力来源：{ {'byok': '用户自带大模型', 'local': '本机 Ollama', 'none': '无（纯规则审查）'}.get(llm.get('mode'), '无') }")
    if bill.get('out_trade_no'):
        lines.append(f"- 订单号：{bill.get('out_trade_no')}")
    lines.append('')
    lines.append(f'> ⚠️ {DISCLAIMER}\n')

    total = len(rule_risks) + len(llm.get('risks') or [])
    lines.append(f'## 一、审查概览\n')
    lines.append(f'- 本地规则命中：**{len(rule_risks)}** 条')
    lines.append(f'- 大模型深度识别：**{len(llm.get("risks") or [])}** 条')
    lines.append(f'- 合计：**{total}** 条\n')

    if rule_risks:
        lines.append('## 二、规则引擎风险（本地，零成本）\n')
        for i, r in enumerate(sorted(rule_risks, key=lambda x: SEVERITY_ORDER.get(norm_severity(x.get('severity')), 9)), 1):
            lines.append(f"### {i}. [{norm_severity(r.get('severity'))}] {r.get('title', '未命名风险')}")
            if r.get('clause_ref'):
                lines.append(f"- 条款定位：{r['clause_ref']}")
            if r.get('text_snippet'):
                lines.append(f"- 原文：{r['text_snippet'][:80]}")
            if r.get('description'):
                lines.append(f"- 说明：{r['description']}")
            if r.get('suggestion'):
                lines.append(f"- 建议：{r['suggestion']}")
            if r.get('legal_basis'):
                lines.append(f"- 依据：{r['legal_basis']}")
            lines.append('')

    if llm.get('ok') and llm.get('risks'):
        lines.append('## 三、大模型深度审查（按维度）\n')
        for i, r in enumerate(sorted(llm['risks'], key=lambda x: SEVERITY_ORDER.get(norm_severity(x.get('severity')), 9)), 1):
            lines.append(f"### {i}. [{norm_severity(r.get('severity'))}] {r.get('title', '未命名风险')}")
            if r.get('dimension'):
                lines.append(f"- 审查维度：{r['dimension']}")
            if r.get('text_snippet'):
                lines.append(f"- 原文：{r['text_snippet'][:80]}")
            if r.get('description'):
                lines.append(f"- 说明：{r['description']}")
            if r.get('suggestion'):
                lines.append(f"- 建议：{r['suggestion']}")
            if r.get('legal_basis'):
                lines.append(f"- 依据：{r['legal_basis']}")
            lines.append('')
    else:
        lines.append('## 三、大模型深度审查\n')
        lines.append('本次未执行大模型深度审查。\n')
        lines.append(f"- 原因：{llm.get('reason', '未知')}\n")
        lines.append('**如何开启**：复制 `config/llm.example.json` 到 '
                     '`~/.workbuddy/config/contract-review/llm.json`，'
                     '填入自己的大模型 Key 后运行 `python scripts/llm_doctor.py` 自检。\n')
        lines.append('**未配置也可用的替代方案**——按以下维度人工自检：\n')
        for d in (pack.get('dimensions') or []):
            lines.append(f"- 【{d.get('id')}】{d.get('desc', '')}")
        lines.append('')

    lines.append('## 四、免责声明\n')
    lines.append(DISCLAIMER)
    lines.append('')
    lines.append('有更好建议：njskills@agent.qq.com')
    return '\n'.join(lines)


def render_checklist(pack: Dict[str, Any]) -> str:
    lines = ['# 合同审查人工自检清单（免费）\n']
    for i, d in enumerate(pack.get('dimensions') or [], 1):
        lines.append(f"{i}. 【{d.get('id')}】{d.get('desc', '')}")
    lines.append('')
    lines.append(f'> {DISCLAIMER}')
    return '\n'.join(lines)


# ===== CLI =====

def main() -> int:
    parser = argparse.ArgumentParser(
        description='合同深度语义审查 v6.0.0（Pay Skill 招牌功能）',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('file', nargs='?', help='合同文件路径（PDF/Word/纯文本）')
    parser.add_argument('--text', default='', help='直接传入合同文本')
    parser.add_argument('--type', default='', help='合同类型（不指定则自动识别）')
    parser.add_argument('--role', default='双方', choices=['甲方', '乙方', '双方'])
    parser.add_argument('--industry', default='', help='行业代码（medical/construction/...）')
    parser.add_argument('--output', '-o', default='', help='报告输出路径（默认 deep_review_report.md）')
    parser.add_argument('--no-pay', action='store_true', help='跳过付费，使用内置基础包')
    parser.add_argument('--no-llm', action='store_true', help='只做规则审查，不调用大模型')
    parser.add_argument('--no-rules', action='store_true', help='跳过本地规则审查')
    parser.add_argument('--payment-proof', default='', help='支付凭证 Payment-Proof')
    parser.add_argument('--feature', default='deep-review', choices=['deep-review', 'enhanced-pack'])
    parser.add_argument('--url', default=pay_client.DEFAULT_RESOURCE_URL, help='服务端地址')
    parser.add_argument('--timeout', type=int, default=30)
    parser.add_argument('--json', action='store_true', help='额外输出结构化 JSON')
    args = parser.parse_args()

    if not args.file and not args.text:
        parser.error('请提供合同文件路径或 --text')

    try:
        text = load_text(args.file, args.text)
    except Exception as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False))
        return 1

    if not text.strip():
        print(json.dumps({'ok': False, 'error': '未提取到合同正文'}, ensure_ascii=False))
        return 1

    # ① 增强包（可能触发 402 退出码 2）
    pack, bill = acquire_pack(args)

    # ② 本地规则审查
    rule_risks = [] if args.no_rules else run_rule_engine(text, args.type, args.industry)

    # ③ 大模型深度审查
    if args.no_llm:
        llm = {'ok': False, 'risks': [], 'mode': 'none', 'reason': '已通过 --no-llm 关闭'}
    else:
        llm = run_llm_review(text, pack, args.role)

    # ④ 报告
    hint = args.file or '（直接传入文本）'
    if llm.get('mode') == 'none' and not rule_risks:
        report = render_checklist(pack)
    else:
        report = render_report(hint, rule_risks, llm, pack, bill)

    out_path = Path(args.output or 'deep_review_report.md')
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding='utf-8')

    summary = {
        'ok': True,
        'report': str(out_path),
        'pack_level': pack.get('pack_level', 'basic'),
        'pack_source': bill.get('source'),
        'paid': bool(bill.get('paid')),
        'llm_mode': llm.get('mode'),
        'rule_risk_count': len(rule_risks),
        'llm_risk_count': len(llm.get('risks') or []),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.json:
        print(json.dumps({'rule_risks': rule_risks, 'llm_risks': llm.get('risks')},
                         ensure_ascii=False, indent=2))
    if llm.get('mode') == 'none':
        print('\n[提示] 未检测到可用大模型，已输出「规则审查 + 人工自检清单」。')
        print('      配置自己的大模型 Key 后可获得 AI 深度审查：python scripts/llm_doctor.py')
    return 0


if __name__ == '__main__':
    sys.exit(main())
