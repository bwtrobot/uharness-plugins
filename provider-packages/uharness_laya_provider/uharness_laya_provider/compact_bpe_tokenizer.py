"""L1 通用低内存流式 HF BPE 分词器加载器（防大词表分词器冷启击穿决策槽配额）。"""

from __future__ import annotations

from dataclasses import dataclass
import gc
import json
from pathlib import Path
import re
from typing import Any, Mapping

_DEFAULT_MIN_BYTES = 4 * 1024 * 1024
_ID_BITS = 24
_ID_MASK = (1 << _ID_BITS) - 1
_MAX_VOCAB_ID = _ID_MASK - 1
_MAX_WORD_CACHE = 4096
_WHITESPACE_CLASS = r"[ \t\n\r\f\v]*"


@dataclass(frozen=True, slots=True)
class _EncodedIds:
    """兼容 tokenizers.Encoding.ids 的轻量不可变编码结果。"""

    ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _AddedTokenSpec:
    """标准化后的 added_tokens 单条规则。"""

    token_id: int
    content: str
    lstrip: bool
    rstrip: bool


@dataclass(frozen=True, slots=True)
class _BpeHeaderConfig:
    """从 tokenizer.json 头部提取的受支持配置。"""

    replace_space: bool
    replacement: str
    prepend_always: bool
    unk_token: str
    added_tokens: tuple[_AddedTokenSpec, ...]


@dataclass(frozen=True, slots=True)
class _ParsedBpeData:
    """流式解析产出的不可变分词器负载。"""

    header: _BpeHeaderConfig
    vocab: dict[str, int]
    keys_arr: Any
    vals_arr: Any


def _parse_added_tokens(raw_items: object) -> tuple[_AddedTokenSpec, ...] | None:
    if not isinstance(raw_items, list):
        return None
    specs: list[_AddedTokenSpec] = []
    for item in raw_items:
        if not isinstance(item, Mapping) or item.get("single_word") or item.get("normalized"):
            return None
        content, tok_id = item.get("content"), item.get("id")
        if not isinstance(content, str) or not content or isinstance(tok_id, bool) or not isinstance(tok_id, int):
            return None
        specs.append(_AddedTokenSpec(tok_id, content, bool(item.get("lstrip")), bool(item.get("rstrip"))))
    return tuple(specs)


def _validate_header(header: Mapping[str, object], added_raw: object) -> _BpeHeaderConfig | None:
    model = header.get("model")
    if not isinstance(model, Mapping) or model.get("type") != "BPE":
        return None
    if not model.get("byte_fallback") or model.get("ignore_merges"):
        return None
    if model.get("continuing_subword_prefix") is not None or model.get("end_of_word_suffix") is not None:
        return None
    pre = header.get("pre_tokenizer")
    if not isinstance(pre, Mapping) or pre.get("type") != "Metaspace" or pre.get("split") is not True:
        return None
    repl, scheme = pre.get("replacement"), pre.get("prepend_scheme")
    if not isinstance(repl, str) or len(repl) != 1 or scheme not in {"always", "first"}:
        return None
    norm = header.get("normalizer")
    if norm is not None:
        if not isinstance(norm, Mapping) or norm.get("type") != "Replace":
            return None
        pat = norm.get("pattern")
        if not isinstance(pat, Mapping) or pat.get("String") != " " or norm.get("content") != repl:
            return None
    specs = _parse_added_tokens(added_raw)
    if specs is None:
        return None
    unk = model.get("unk_token")
    # Metaspace 预分词器本身即按 replacement 替换空格，无论 normalizer 为 None 还是同字符 Replace。
    return _BpeHeaderConfig(True, repl, scheme == "always", unk if isinstance(unk, str) else "<unk>", specs)


def _parse_header_block(header_lines: list[str], added_lines: list[str]) -> _BpeHeaderConfig | None:
    joined = "".join(header_lines).rstrip().rstrip(",")
    try:
        header = json.loads(f"{joined}\n  }}\n}}")
        added_raw = json.loads("".join(added_lines).rstrip().rstrip(",")) if added_lines else []
    except json.JSONDecodeError:
        return None
    return _validate_header(header, added_raw) if isinstance(header, Mapping) else None


def _read_header_and_vocab(fh: Any) -> tuple[_BpeHeaderConfig, dict[str, int]] | None:
    header_lines: list[str] = []
    added_lines: list[str] = []
    in_added = False
    header_cfg: _BpeHeaderConfig | None = None
    for line in fh:
        s = line.strip()
        if s.startswith('"added_tokens": ['):
            in_added, added_lines = True, ["["]
        elif in_added:
            added_lines.append(line)
            if s in ("]", "],"):
                in_added = False
        elif s.startswith('"vocab": {'):
            header_cfg = _parse_header_block(header_lines, added_lines)
            break
        else:
            header_lines.append(line)
    if header_cfg is None:
        return None
    vocab: dict[str, int] = {}
    for line in fh:
        s = line.strip()
        if s in ("}", "},"):
            break
        colon = s.rfind(":")
        if colon <= 0:
            return None
        tok_id = int(s[colon + 1 :].strip().rstrip(","))
        if tok_id < 0 or tok_id > _MAX_VOCAB_ID:
            return None
        vocab[json.loads(s[:colon])] = tok_id
    return (header_cfg, vocab) if vocab else None


def _read_merges_arrays(fh: Any, vocab: dict[str, int], np_mod: Any) -> tuple[Any, Any] | None:
    found_merges = False
    for line in fh:
        s = line.strip()
        if s.startswith('"merges": ['):
            found_merges = True
            if s.endswith("]") or s.endswith("],"):
                return np_mod.array([], dtype=np_mod.uint64), np_mod.array([], dtype=np_mod.uint64)
            break
    if not found_merges:
        return None
    merge_keys: list[int] = []
    merge_vals: list[int] = []
    in_pair, pair_first, rank, saw_entry = False, None, 0, False
    for line in fh:
        s = line.strip()
        if not s:
            continue
        if not in_pair and s in ("]", "],"):
            break
        if s == "[":
            in_pair, pair_first, saw_entry = True, None, True
        elif in_pair and s in ("]", "],"):
            if pair_first is not None:
                return None
            in_pair = False
        elif in_pair and s.startswith('"'):
            tok_s = json.loads(s.rstrip(","))
            if pair_first is None:
                pair_first = tok_s
                continue
            a, b, m = vocab.get(pair_first), vocab.get(tok_s), vocab.get(pair_first + tok_s)
            if a is not None and b is not None and m is not None:
                merge_keys.append((a << _ID_BITS) | b)
                merge_vals.append((rank << _ID_BITS) | m)
            rank += 1
            pair_first = None
        else:
            # 遇到未实现解析的 merges 条目（如 HF 字符串格式 "a b" 或单行数组）立即 fail-closed 回退原生分词器。
            return None
    if in_pair or (saw_entry and rank == 0):
        return None
    keys_arr = np_mod.array(merge_keys, dtype=np_mod.uint64)
    vals_arr = np_mod.array(merge_vals, dtype=np_mod.uint64)
    del merge_keys, merge_vals
    order = np_mod.argsort(keys_arr)
    keys_arr, vals_arr = keys_arr[order], vals_arr[order]
    del order
    gc.collect()
    return keys_arr, vals_arr


def _stream_parse_bpe_file(tok_path: Path, np_mod: Any) -> _ParsedBpeData | None:
    """逐行流式读取 pretty-printed tokenizer.json，避免整文件 UCS-4 内存尖峰。"""
    with tok_path.open("r", encoding="utf-8", buffering=65536) as fh:
        hv = _read_header_and_vocab(fh)
        if hv is None:
            return None
        header_cfg, vocab = hv
        merges_res = _read_merges_arrays(fh, vocab, np_mod)
        if merges_res is None:
            return None
        keys_arr, vals_arr = merges_res
    return _ParsedBpeData(header_cfg, vocab, keys_arr, vals_arr)


def _read_special_token_name(tcfg: Mapping[str, object], key: str, default: str) -> str:
    val = tcfg.get(key)
    if isinstance(val, str) and val:
        return val
    if isinstance(val, Mapping) and isinstance(val.get("content"), str) and val["content"]:
        return str(val["content"])
    return default


def _build_added_regex(specs: tuple[_AddedTokenSpec, ...]) -> tuple[re.Pattern[str] | None, dict[str, int]]:
    if not specs:
        return None, {}
    ordered = sorted(specs, key=lambda item: len(item.content), reverse=True)
    parts: list[str] = []
    lookup: dict[str, int] = {}
    for item in ordered:
        lookup[item.content] = item.token_id
        prefix = _WHITESPACE_CLASS if item.lstrip else ""
        suffix = _WHITESPACE_CLASS if item.rstrip else ""
        parts.append(f"{prefix}{re.escape(item.content)}{suffix}")
    return re.compile("|".join(parts)), lookup


class CompactBpeTokenizer:
    """基于排序 uint64 merge 表的低内存 BPE 分词器（兼容 transformers 与 tokenizers 调用接口）。"""

    def __init__(self, parsed: _ParsedBpeData, np_mod: Any, tok_cfg: Mapping[str, object]) -> None:
        self._cfg, self._vocab = parsed.header, parsed.vocab
        self._keys, self._vals, self._np = parsed.keys_arr, parsed.vals_arr, np_mod
        self._id_to_tok = [""] * (max(self._vocab.values()) + 1)
        for tok_str, tok_id in self._vocab.items():
            self._id_to_tok[tok_id] = tok_str
        unk_id = self._vocab.get(self._cfg.unk_token, 0)
        self._byte_ids = tuple(self._vocab.get(f"<0x{byte_val:02X}>", unk_id) for byte_val in range(256))
        self._added_re, self._added_map = _build_added_regex(self._cfg.added_tokens)
        self.cls_token = _read_special_token_name(tok_cfg, "cls_token", "<bos>")
        self.sep_token = _read_special_token_name(tok_cfg, "sep_token", "<eos>")
        self.mask_token = _read_special_token_name(tok_cfg, "mask_token", "<mask>")
        self.pad_token = _read_special_token_name(tok_cfg, "pad_token", "<pad>")
        self.cls_token_id = self._vocab.get(self.cls_token)
        self.sep_token_id = self._vocab.get(self.sep_token)
        self.mask_token_id = self._vocab.get(self.mask_token)
        self.pad_token_id = self._vocab.get(self.pad_token)
        self._word_cache: dict[str, tuple[int, ...]] = {}

    def token_to_id(self, token: str) -> int | None:
        return self._vocab.get(token)

    def _lookup_merge(self, left_id: int, right_id: int) -> tuple[int, int] | None:
        key = self._np.uint64((left_id << _ID_BITS) | right_id)
        idx = int(self._np.searchsorted(self._keys, key))
        if idx < len(self._keys) and self._keys[idx] == key:
            packed = int(self._vals[idx])
            return packed >> _ID_BITS, packed & _ID_MASK
        return None

    def _best_merge_step(self, ids: list[int]) -> tuple[int, int]:
        best_rank, best_idx, best_new = 1 << 40, -1, -1
        for i in range(len(ids) - 1):
            hit = self._lookup_merge(ids[i], ids[i + 1])
            if hit is not None and hit[0] < best_rank:
                best_rank, best_new, best_idx = hit[0], hit[1], i
        return best_idx, best_new

    def _bpe_word(self, word: str) -> tuple[int, ...]:
        cached = self._word_cache.get(word)
        if cached is not None:
            return cached
        ids: list[int] = []
        for ch in word:
            cid = self._vocab.get(ch)
            if cid is not None:
                ids.append(cid)
            else:
                ids.extend(self._byte_ids[b] for b in ch.encode("utf-8"))
        while len(ids) >= 2:
            best_idx, best_new = self._best_merge_step(ids)
            if best_idx < 0:
                break
            ids[best_idx : best_idx + 2] = [best_new]
        result = tuple(ids)
        if len(self._word_cache) < _MAX_WORD_CACHE:
            self._word_cache[word] = result
        return result

    def _encode_plain(self, text: str, prepend: bool) -> list[int]:
        if not text:
            return []
        repl = self._cfg.replacement
        norm = text.replace(" ", repl) if self._cfg.replace_space else text
        if prepend and not norm.startswith(repl):
            norm = repl + norm
        out: list[int] = []
        start = 0
        for idx in range(1, len(norm)):
            if norm[idx] == repl:
                out.extend(self._bpe_word(norm[start:idx]))
                start = idx
        out.extend(self._bpe_word(norm[start:]))
        return out

    def _resolve_added_id(self, matched: str) -> int:
        direct = self._added_map.get(matched)
        if direct is not None:
            return direct
        for candidate in (matched.lstrip(" \t\n\r\f\v"), matched.rstrip(" \t\n\r\f\v"), matched.strip(" \t\n\r\f\v")):
            found = self._added_map.get(candidate)
            if found is not None:
                return found
        raise KeyError(matched)

    def encode_ids(self, text: str, *, add_special_tokens: bool = True) -> list[int]:
        out: list[int] = [self.cls_token_id] if (add_special_tokens and self.cls_token_id is not None) else []
        if self._added_re is None:
            out.extend(self._encode_plain(text, True))
        else:
            pos, first_seg = 0, True
            for match in self._added_re.finditer(text):
                if match.start() > pos:
                    out.extend(self._encode_plain(text[pos : match.start()], self._cfg.prepend_always or first_seg))
                out.append(self._resolve_added_id(match.group(0)))
                pos, first_seg = match.end(), False
            if pos < len(text):
                out.extend(self._encode_plain(text[pos:], self._cfg.prepend_always or first_seg))
        if add_special_tokens and self.sep_token_id is not None:
            out.append(self.sep_token_id)
        return out

    def encode(self, text: str, add_special_tokens: bool = False) -> _EncodedIds:
        return _EncodedIds(tuple(self.encode_ids(text, add_special_tokens=add_special_tokens)))

    def __call__(
        self,
        text: str,
        add_special_tokens: bool = True,
        truncation: bool = False,
        max_length: int | None = None,
        **_kwargs: object,
    ) -> dict[str, list[int]]:
        ids = self.encode_ids(text, add_special_tokens=add_special_tokens)
        if truncation and max_length is not None:
            ids = ids[:max_length]
        return {"input_ids": ids}

    def decode(self, ids: Any, skip_special_tokens: bool = False) -> str:
        special_ids = {item.token_id for item in self._cfg.added_tokens} if skip_special_tokens else set()
        pieces = [
            self._id_to_tok[int(i)]
            for i in ids
            if 0 <= int(i) < len(self._id_to_tok) and int(i) not in special_ids
        ]
        return "".join(pieces).replace(self._cfg.replacement, " ")


def _load_tok_config(tok_dir: Path) -> Mapping[str, object]:
    merged: dict[str, object] = {}
    for fname in ("special_tokens_map.json", "tokenizer_config.json"):
        path = tok_dir / fname
        if not path.is_file() or path.is_symlink():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(raw, Mapping):
            merged.update(raw)
    return merged


def try_load_compact_bpe_tokenizer(
    tok_dir_or_file: Path,
    *,
    min_bytes: int = _DEFAULT_MIN_BYTES,
    np_mod: Any = None,
) -> CompactBpeTokenizer | None:
    """按需流式加载大词表 HF BPE tokenizer.json；不满足条件或格式不兼容时返回 None 透明回退。"""
    tok_path = tok_dir_or_file / "tokenizer.json" if tok_dir_or_file.is_dir() else tok_dir_or_file
    if tok_path.is_symlink() or not tok_path.is_file():
        return None
    try:
        if tok_path.stat().st_size < min_bytes:
            return None
    except OSError:
        return None
    if np_mod is None:
        try:
            import numpy as np_imported  # type: ignore[import-not-found]

            np_mod = np_imported
        except Exception:
            return None
    try:
        parsed = _stream_parse_bpe_file(tok_path, np_mod)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if parsed is None:
        return None
    tok = CompactBpeTokenizer(parsed, np_mod, _load_tok_config(tok_path.parent))
    if tok.cls_token_id is None or tok.sep_token_id is None or tok.mask_token_id is None:
        return None
    return tok


__all__ = ["CompactBpeTokenizer", "try_load_compact_bpe_tokenizer"]
