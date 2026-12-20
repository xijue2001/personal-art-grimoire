"""Group visible recipes without changing the exact identities used by edits and trash."""
from collections import defaultdict
from decimal import Decimal
import re
import unicodedata

from .metadata import search_term
from .prompts import artist_members


TOLERANCE = Decimal('0.10')
MAX_SIMILAR_ARTISTS = 64  # Bound work for single-member suggestions in long prompts.


def signature(positive):
    names, weights = [], []
    for name, scope in artist_members(positive):
        names.append(search_term(unicodedata.normalize('NFKC', name[7:])))
        weights.append(scope)
    return tuple(names), tuple(weights)


def simple_weight(scope):
    if not scope:
        return Decimal(1)
    if len(scope) == 1 and scope[0][0] == '::':
        return Decimal(scope[0][1])
    return None


def compatible(left, right):
    """Compare weights only after verifying ordered names and model version."""
    for a, b in zip(left, right, strict=True):
        if a == b:
            continue
        x, y = simple_weight(a), simple_weight(b)
        if x is None or y is None or min(x, y) <= 0 or abs(x - y) > TOLERANCE:
            return False
    return True


def priority(row):
    # Prefer a readable, frequent recipe. Break ties by the original catalog number.
    return (-row['present'], -row['matches'], row['style_ordinal'] or float('inf'), row['style_key'])


def brief(row):
    return {k: row[k] for k in ('style_key', 'digest', 'present', 'title', 'default_title',
                                'matches', 'favorite', 'model_version')}


class StyleIndex:
    """An immutable view for one library. Build it once per catalog change."""

    def __init__(self, records):
        self.rows = {}
        models = defaultdict(list)
        self.names = {}
        self.weights = {}
        self.manual = set()
        buckets = defaultdict(list)
        pinned = defaultdict(list)
        for record in records:
            row = dict(record)
            key, model = row['style_key'], row['model_version']
            models[row.pop('original_key')].append(key)
            names, weights = signature(row.pop('positive'))
            self.names[key], self.weights[key] = names, weights
            cluster = row.pop('cluster')
            self.rows[key] = row
            if cluster:
                self.manual.add(key)
                pinned[cluster, model].append(key)
            elif model and names:
                buckets[model, names].append(key)
            else:
                pinned[key, model].append(key)

        self.siblings = {key: keys for keys in models.values() for key in keys}
        self.groups = []
        self.group_of = {}
        for keys in pinned.values():
            self._group(sorted(keys, key=lambda k: priority(self.rows[k])))
        for keys in buckets.values():
            groups = []
            for key in sorted(keys, key=lambda k: priority(self.rows[k])):
                # Complete linkage prevents 0.8 -> 0.9 -> 1.0 from collapsing into one.
                for group in groups:
                    if all(compatible(self.weights[key], self.weights[other]) for other in group):
                        group.append(key)
                        break
                else:
                    groups.append([key])
            for group in groups:
                self._group(group)
        self.groups.sort(key=lambda g: (not self.rows[g[0]]['model_version'], self.rows[g[0]]['model_version'],
                                        self.rows[g[0]]['style_ordinal'] or float('inf'), g[0]))
        self.related = defaultdict(dict)
        self._similarities()
        self.words = {k: search_term(' '.join(r[field] or '' for field in
                      ('artist_text', 'model', 'default_title', 'title', 'notes'))) for k, r in self.rows.items()}

    def _group(self, keys):
        group = tuple(keys)
        self.groups.append(group)
        for key in group:
            self.group_of[key] = group

    def _relate(self, a, b, reason):
        first, second = self.group_of[a][0], self.group_of[b][0]
        if first != second:
            self.related[first].setdefault(second, (a, b, reason))
            self.related[second].setdefault(first, (b, a, reason))

    def _similarities(self):
        ordered, unordered, substitutions = defaultdict(list), defaultdict(list), defaultdict(list)
        for key, names in self.names.items():
            version = self.rows[key]['model_version']
            if not names or not version:
                continue
            ordered[version, names].append(key)
            bag = version, tuple(sorted(names))
            for other in unordered[bag]:
                if names != self.names[other]:
                    self._relate(key, other, '画师顺序不同')
                elif self.group_of[key] != self.group_of[other] and compatible(self.weights[key], self.weights[other]):
                    self._relate(key, other, '权重接近，当前分开展示')
            unordered[bag].append(key)

        for (version, names), keys in ordered.items():
            if not 2 <= len(names) <= MAX_SIMILAR_ARTISTS:
                continue
            for pos in range(len(names)):
                rest = names[:pos] + names[pos + 1:]
                for key in keys:
                    w = simple_weight(self.weights[key][pos])
                    if len(names) >= 5 or (w is not None and 0 < w <= Decimal('0.3')):
                        for other in ordered.get((version, rest), ()):
                            self._relate(key, other, f'第 {pos + 1} 位增减一人')
                    if len(names) >= 5:
                        slot = substitutions[version, rest, pos]
                        for other in slot:
                            if names[pos] != self.names[other][pos]:
                                self._relate(key, other, f'第 {pos + 1} 位画师不同')
                        slot.append(key)

    def select(self, query, model, mode, aliases):
        terms = []
        for text in re.split('[,，]', query[:500]):
            term = search_term(text)
            word = term.removeprefix('-').strip()
            if word:
                terms.append((term.startswith('-'), word, aliases.get(word, word)))

        def matches(key):
            row = self.rows[key]
            return (not model or model in (row['model_version'], row['model'])) and (
                mode != 'favorite' or row['favorite']) and all(
                (word in self.words[key] or alias in self.words[key]) != exclude for exclude, word, alias in terms)

        for group in self.groups:
            if mode == 'similar' and not self.related.get(group[0]):
                continue
            if mode == 'variants' and len(group) == 1:
                continue
            key = next((k for k in group if matches(k)), None)
            if key:
                yield self.summary(key)

    def summary(self, key):
        group = self.group_of[key]
        return dict(self.rows[key], variant_count=len(group), main_key=group[0],
                    group_matches=sum(self.rows[k]['matches'] for k in group),
                    similar_count=len(self.related.get(group[0], {})), manual=key in self.manual)

    def difference(self, main, key):
        if main == key:
            return '主版本'
        if self.names[main] != self.names[key]:
            return '手动合并'
        changes = []
        for pos, (a, b) in enumerate(zip(self.weights[main], self.weights[key]), 1):
            if a == b:
                continue
            x, y = simple_weight(a), simple_weight(b)
            if x != y:
                changes.append(f'第 {pos} 位 {x} → {y}' if None not in (x, y) else f'第 {pos} 位括号变化')
        if not changes:
            return '写法不同'
        return changes[0] if len(changes) == 1 else f'{len(changes)} 处权重变化'

    def detail(self, key, model):
        if key not in self.rows:
            raise LookupError('画师串未入典')
        # Different models keep separate cards, including identical expressions.
        models = self.siblings[key]
        if model:
            key = next((k for k in models if model in (self.rows[k]['model_version'], self.rows[k]['model'])), None)
            if not key:
                raise LookupError('该模型下没有这组画师串')
        group = self.group_of[key]
        variants = [dict(brief(self.rows[k]), difference=self.difference(group[0], k)) for k in group]
        similar = [dict(brief(self.rows[b]), reason=reason, source=self.rows[a]['default_title'],
                        artist_text=self.rows[b]['artist_text'], group_size=len(self.group_of[b]))
                   for a, b, reason in self.related.get(group[0], {}).values()]
        similar.sort(key=lambda r: (-r['matches'], r['default_title']))
        return dict(entry=self.summary(key), variants=variants, similar=similar,
                    models=[dict(model=self.rows[k]['model_version'], matches=self.rows[k]['matches'], style_key=k)
                            for k in models if self.rows[k]['model_version']])
