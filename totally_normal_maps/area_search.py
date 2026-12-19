"""Optional human-facing search, separate from reproducible catalogue exports."""
import re
import unicodedata


def normalize(value):
    return ''.join(c for c in unicodedata.normalize('NFKD', value.casefold())
                   if not unicodedata.combining(c))


def words(value):
    return re.sub(r'[\W_]+', ' ', normalize(value)).strip()


class NameIndex:
    """Preserve the catalogue's name/ID order within each relevance bucket."""

    def __init__(self, areas, regions):
        self.entries = {}
        self.suffixes = {}
        for region_id, labels in regions.items():
            for label in labels:
                if label:
                    self.suffixes.setdefault(words(label), set()).add(region_id)
        for uid, area in areas.items():
            names = [area['name'], *area.get('aliases', ()), area.get('name_with_type'),
                     area.get('authority_name'), area.get('code')]
            identifiers = (uid, area.get('source_id'))
            self.entries[uid] = (tuple(dict.fromkeys(words(n) for n in names if n)),
                                 tuple(normalize(n) for n in identifiers if n),
                                 area.get('province_id') or area.get('state_id'))

    def ranked(self, candidates, query):
        raw = normalize(query.strip())
        term = words(query)
        if not term:
            return []
        # Longest region first (West Virginia before Virginia). Also match the
        # whole name, so a place like New York is never split unconditionally.
        local, comma, suffix = raw.rpartition(',')
        strict = self.suffixes.get(words(suffix)) if comma else None
        scope = strict
        if strict:
            local = words(local)
            if not local:
                return []
        else:
            for split in re.finditer(' ', term):
                scope = self.suffixes.get(term[split.end():])
                if scope:
                    local = term[:split.start()]
                    break
        buckets = ([], [], [])
        for uid in candidates:
            names, ids, region = self.entries[uid]
            if strict and region not in strict:
                continue
            if raw in ids:
                buckets[0].append(uid)
                continue
            terms = (term,)
            if scope and region in scope:
                terms = (local,) if strict else (term, local)
            if any(t in names for t in terms):
                buckets[0].append(uid)
            elif any(name.startswith(terms) for name in names):
                buckets[1].append(uid)
            elif any(t in name for name in names for t in terms):
                buckets[2].append(uid)
        return [uid for bucket in buckets for uid in bucket]
