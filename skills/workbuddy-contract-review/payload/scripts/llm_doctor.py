#!/usr/bin/env python3
"""
BYOK 配置自检工具 v6.0.0

一条命令排查「为什么深度审查没跑起来」：
  python scripts/llm_doctor.py

检查项：
  1. 配置文件是否存在、位置是否正确
  2. API Key 是否填写（展示时脱敏）
  3. base_url 是否可解析、端点是否可达
  4. 模型是否可调用（真实发一条最小请求）
  5. 本机 Ollama 是否可用（作为本地兜底探测）

退出码：0 = 可用；1 = 不可用（会给出明确的下一步指引，绝不只返回一句报错）
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict

try:
    from llm_client import (
        CONFIG_PATH, load_config, load_providers, is_configured, config_source,
        mask_secret, chat, list_models, probe_local_ollama, DEFAULTS,
    )
except ImportError:  # 支持从任意工作目录直接运行
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from llm_client import (
        CONFIG_PATH, load_config, load_providers, is_configured, config_source,
        mask_secret, chat, list_models, probe_local_ollama, DEFAULTS,
    )


def run_checks() -> Dict[str, Any]:
    result: Dict[str, Any] = {
        'config_path': str(CONFIG_PATH),
        'config_exists': CONFIG_PATH.exists(),
        'checks': [],
        'mode': 'none',
        'ready': False,
        'guidance': [],
    }

    cfg = load_config()
    providers = load_providers()
    plist = providers.get('providers', []) if isinstance(providers, dict) else []

    # 1. 配置文件（支持环境变量指定路径，避免误报“未找到”）
    source = config_source()
    result['config_source'] = source
    if source.startswith(('env:', 'user:')):
        result['checks'].append(('配置文件', True, source))
    else:
        result['checks'].append(('配置文件', False, f'未找到 {CONFIG_PATH}'))
        result['guidance'].append(
            '复制 config/llm.example.json 到 ~/.workbuddy/config/contract-review/llm.json，'
            '填入自己的 base_url、model 与 api_key'
        )

    # 2. API Key
    key_ok = is_configured(cfg)
    result['checks'].append((
        'API Key',
        key_ok,
        f"已填写（{mask_secret(cfg.get('api_key', ''))}）" if key_ok else '未填写',
    ))
    if not key_ok:
        result['guidance'].append('在配置文件中填写 api_key（密钥只存本机，不会随 Skill 上传）')

    # 3. base_url
    base_url = str(cfg.get('base_url', '')).strip()
    if base_url:
        result['checks'].append(('接口地址', True, base_url))
    else:
        result['checks'].append(('接口地址', False, 'base_url 为空'))
        result['guidance'].append('从 config/providers.json 中选一家厂商，填入其 base_url')

    # 4. 真实调用
    call_ok = False
    if key_ok and base_url:
        try:
            text = chat(
                [{'role': 'user', 'content': '回复两个字：可用'}],
                cfg, max_tokens=16, timeout=60,
            )
            call_ok = bool(text.strip())
            result['checks'].append((
                '模型调用', call_ok,
                f"模型 {cfg.get('model')} 返回：{text.strip()[:30] or '（空响应）'}",
            ))
        except Exception as exc:
            result['checks'].append(('模型调用', False, str(exc)[:300]))
            result['guidance'].append('检查 api_key 是否有效、余额是否充足、base_url 与 model 是否匹配')
    else:
        result['checks'].append(('模型调用', False, '前置条件未满足，已跳过'))

    # 5. 模型列表（可选）
    if call_ok:
        try:
            models = list_models(cfg)
            result['available_models_count'] = len(models)
        except Exception:
            pass

    # 6. 本地 Ollama 兜底探测
    ollama_ok = probe_local_ollama()
    result['checks'].append((
        '本地 Ollama', ollama_ok,
        '本机 11434 端口可用' if ollama_ok else '本机未检测到 Ollama（可选，不影响使用）',
    ))

    # 结论
    if call_ok:
        result['mode'] = 'byok'
        result['ready'] = True
    elif ollama_ok:
        result['mode'] = 'local'
        result['ready'] = True
        result['guidance'].append(
            '未配置云端 Key，但检测到本机 Ollama，可在配置中把 base_url 设为 '
            'http://localhost:11434/v1 使用本地模型'
        )
    else:
        result['mode'] = 'none'
        result['ready'] = False
        result['guidance'].append(
            '当前无可用大模型，深度审查将降级为「规则审查 + 人工自检清单」，基础功能不受影响'
        )

    result['provider'] = cfg.get('provider')
    result['current_model'] = cfg.get('model')
    result['known_providers'] = [p.get('name') for p in plist]
    return result


def main() -> int:
    result = run_checks()
    print('=' * 62)
    print('  BYOK 大模型配置自检 v6.0.0')
    print('=' * 62)

    for name, ok, detail in result['checks']:
        flag = '✅' if ok else '⚠️ '
        print(f'  {flag} {name:<10} {detail}')

    print('-' * 62)
    print(f"  当前模式：{result['mode']}   就绪：{'是' if result['ready'] else '否'}")
    if result.get('current_model'):
        print(f"  当前模型：{result['current_model']}")
    print(f"  配置文件：{result['config_path']}")
    print('-' * 62)

    if result['guidance']:
        print('  下一步：')
        for i, g in enumerate(result['guidance'], 1):
            print(f'    {i}. {g}')
    print('=' * 62)

    if '--json' in sys.argv:
        print(json.dumps(result, ensure_ascii=False, indent=2))

    return 0 if result['ready'] else 1


if __name__ == '__main__':
    sys.exit(main())
