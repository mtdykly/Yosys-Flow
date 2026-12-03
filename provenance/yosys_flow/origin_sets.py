"""Operation-scoped set views of immutable, shared provenance arrays."""

PLAN_INLINE_LIMIT = 65536


class OriginMatcher:
    def __init__(self, seeds):
        self.seeds = set(seeds)
        self.matches = {}

    def intersects(self, origins):
        key = id(origins)
        if key not in self.matches:
            # Retain the array: an object ID must never be reused in this query.
            self.matches[key] = (origins, not self.seeds.isdisjoint(origins))
        return self.matches[key][1]


class OriginSets:
    def __init__(self):
        self.identities, self.canonical = {}, {}
        self.groups, self.unions, self.ordered = [], {}, {}
        self.sorted_sets = {}

    def group(self, values):
        key = id(values)
        if key not in self.identities:
            sources = frozenset(values)
            if sources not in self.canonical:
                self.canonical[sources] = len(self.groups)
                self.groups.append(sources)
            self.identities[key] = (values, self.canonical[sources])
        return self.identities[key][1]

    def ids(self, arrays):
        return tuple(sorted({self.group(values) for values in arrays}))

    def union_ids(self, groups):
        if groups not in self.unions:
            self.unions[groups] = (self.groups[groups[0]] if len(groups) == 1 else
                                   frozenset().union(*(self.groups[g] for g in groups)))
        return self.unions[groups]

    def union(self, arrays):
        return self.union_ids(self.ids(arrays))

    def ordered_union(self, arrays):
        groups = self.ids(arrays)
        if groups not in self.ordered:
            values = self.union_ids(groups)
            if values not in self.sorted_sets:self.sorted_sets[values] = sorted(values)
            self.ordered[groups] = self.sorted_sets[values]
        return self.ordered[groups]


def pack_plan_sources(document, pool=None, encoding='shared_source_sets_v2'):
    """Keep large plans linear in unique sets, including after JSON encoding."""
    slots = [(cell, 'origin_ids', 'origin_set_id') for cell in document['region']['cells']]
    slots += [(output, 'recorded_source_ids', 'recorded_source_set_id') for output in document['outputs']]
    if sum(len(row[field]) for row, field, _ in slots) <= PLAN_INLINE_LIMIT:
        return
    pool = pool or OriginSets()
    local = {}
    for row, field, ref_field in slots:
        group = pool.group(row.pop(field))
        local.setdefault(group, str(len(local)))
        row[ref_field] = local[group]
    document['source_set_encoding'] = encoding
    if encoding == 'shared_source_sets_v1':
        document['source_sets'] = {i:sorted(pool.groups[g]) for g,i in local.items()}
    elif encoding == 'shared_source_sets_v2':
        # Store the common members once. Unlike identical-set interning this
        # also shares nearly equal candidate sets. No member is discarded.
        groups = [pool.groups[g] for g in local]
        common = frozenset.intersection(*groups) if groups else frozenset()
        document['source_set_base'] = sorted(common)
        document['source_sets'] = {i:sorted(pool.groups[g]-common) for g,i in local.items()}
    else:
        raise ValueError('unsupported source set encoding')


def cell_origins(document, cell):
    if 'origin_ids' in cell:return cell['origin_ids']
    return source_members(document, cell['origin_set_id'])


def source_members(document, ident):
    values = document['source_sets'][ident]
    if document.get('source_set_encoding') == 'shared_source_sets_v2':
        return sorted(set(document['source_set_base']).union(values))
    return values
