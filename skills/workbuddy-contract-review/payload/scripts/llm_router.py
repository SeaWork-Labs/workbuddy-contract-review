#!/usr/bin/env python3
"""
大模型路由判定 v6.0.0

决定一次深度审查用哪条算力通道，保证「任何情况下都不走进死路」：

    byok  → 用户自带 Key（首选，合同正文只发往用户自己的端点）
    local → 本机 Ollama（用户自己的机器，零上传）
    none  → 纯规则审查（零依赖，必定可用）

判定顺序：
  1. 配置了可用的 api_key        → byok
  2. 未配置但本机 Ollama 可用    → local（自动改写 base_url）
  3. 都不满足                    → none（调用方必须给出降级路径）

用法：
    from llm_router import resolve
    route = resolve()
    if route['mode'] == 'none':
        ...降级...
"""

import sys
from pathlib import Path
from typing import Any, Dict, Optional

try:
    from llm_client import load_config, is_configured, probe_local_ollama, DEFAULTS
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from llm_client import load_config, is_configured, probe_local_ollama, DEFAULTS

LOCAL_OLLAMA_BASE = 'http://localhost:11434/v1'

MODE_DESC = {
    'byok': '用户自带大模型（合同正文只发往用户自己配置的端点）',
    'local': '本机 Ollama 本地模型（不出本机）',
    'none': '无可用大模型，走纯规则审查降级',
}


def resolve(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """返回路由结果 {mode, desc, cfg, reason}"""
    cfg = dict(cfg or load_config())

    if is_configured(cfg):
        return {
            'mode': 'byok',
            'desc': MODE_DESC['byok'],
            'cfg': cfg,
            'reason': f"已配置 provider={cfg.get('provider')} model={cfg.get('model')}",
        }

    if probe_local_ollama():
        local_cfg = dict(cfg)
        local_cfg['base_url'] = LOCAL_OLLAMA_BASE
        local_cfg['model'] = cfg.get('model') if 'ollama' in str(cfg.get('base_url', '')) else 'qwen3:8b'
        # Ollama 不做鉴权，但需要非空占位以通过客户端校验
        local_cfg['api_key'] = local_cfg.get('api_key') or 'ollama-local'
        return {
            'mode': 'local',
            'desc': MODE_DESC['local'],
            'cfg': local_cfg,
            'reason': '未配置云端 Key，但本机 Ollama 可用，已自动切换到本地模型',
        }

    return {
        'mode': 'none',
        'desc': MODE_DESC['none'],
        'cfg': cfg,
        'reason': '未配置 API Key，且本机未检测到 Ollama',
    }


def describe(route: Dict[str, Any]) -> str:
    """生成给用户看的透明说明（红线：算力归属必须明示）"""
    return f"本次算力来源：{route['desc']}（{route['reason']}）"


def main() -> int:
    import json
    route = resolve()
    out = {
        'mode': route['mode'],
        'desc': route['desc'],
        'reason': route['reason'],
        'base_url': route['cfg'].get('base_url'),
        'model': route['cfg'].get('model'),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if route['mode'] != 'none' else 1


if __name__ == '__main__':
    sys.exit(main())
