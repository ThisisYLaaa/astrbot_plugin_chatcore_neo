"""Single model registry for every CCN instance and conversation."""
import json
import logging
from collections import ChainMap

from .interject import _atomic_write_json
from .judge import list_chat_provider_ids
from .memory.embedder import Embedder, provider_pid

KEYS = ('provider_embedding', 'memory_summary_model', 'impression_model',
        'nsfw_plot_model', 'intent_model', 'judge_model')
log = logging.getLogger("astrbot")


def _read(path):
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"模型配置应为对象 {path.name}")
    return data


class GlobalModels:
    def __init__(self, root, template):
        self.path = root / "global_models.json"
        if self.path.exists():
            data = _read(self.path)
        else:
            # Read legacy files before AstrBot normalizes instance configs.
            files = sorted((root / 'instances').glob('*/config.json'),
                           key=lambda p: (p.parent.name != 'default', p.parent.name))
            sources = [_read(p) for p in files] + [template or {}]
            data = {k: next((src[k] for src in sources if k in src), '') for k in KEYS}
            data.update(_read(root / 'interject' / 'settings.json'))
        self.values = {k: str(data.get(k) or '').strip() for k in KEYS}
        self.cache_origin = data.get('_embedding_cache_origin', self.values['provider_embedding'])
        if not self.path.exists():
            _atomic_write_json(self.path, self.values)

    def overlay(self, cfg):
        return ChainMap(self.values, cfg)

    def bind_cache(self, embedder):
        # Preserve the installed model's cache. Other models must not reuse
        # vectors just because the input text or dimension happens to match.
        if embedder.provider_id != self.cache_origin:
            embedder.cache_namespace = 'provider:' + embedder.provider_id + ':'

    def describe(self, context):
        chat = list_chat_provider_ids(context)
        try:
            embeddings = sorted({provider_pid(p) for p in context.get_all_embedding_providers()
                                 if hasattr(p, 'get_embedding') and provider_pid(p)})
        except Exception:
            embeddings = []
        missing = [k for k, v in self.values.items() if v and
                   v not in (embeddings if k == 'provider_embedding' else chat)]
        return dict(values=dict(self.values), chat=chat, embeddings=embeddings, missing=missing)

    def report(self, context):
        missing = self.describe(context)['missing']
        log.info('[chatcore_neo] 全局辅助模型 已指定=%d 未注册=%s',
                 sum(bool(v) for v in self.values.values()), missing)

    def update(self, plugin, changes):
        if not isinstance(changes, dict) or not changes or set(changes).difference(KEYS):
            raise ValueError('只接受全局辅助模型字段')
        choices = self.describe(plugin.context)
        new = dict(self.values)
        for k, v in changes.items():
            if not isinstance(v, str):
                raise ValueError('模型 ID 应为字符串')
            v = v.strip()
            options = choices['embeddings' if k == 'provider_embedding' else 'chat']
            if v and v != new[k] and v not in options:
                raise ValueError(f'{k} 未找到对应类型的提供商')
            new[k] = v
        swaps = []
        if new['provider_embedding'] != self.values['provider_embedding']:
            for rt in plugin._runtimes.values():
                mem = rt.memory
                emb = Embedder(plugin.context, new['provider_embedding'], mem.embedder.db_path)
                self.bind_cache(emb)
                swaps.append((mem, emb))
        saved = {**new, '_embedding_cache_origin': self.cache_origin}
        _atomic_write_json(self.path, saved)
        self.values.update(new)
        for mem, emb in swaps:
            mem.embedder = mem.graph_retriever.embedder = emb
        return self.describe(plugin.context)
