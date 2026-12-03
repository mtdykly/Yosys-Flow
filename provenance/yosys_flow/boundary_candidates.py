"""Bounded, deterministic candidate discovery; samples NEVER authorize a union.

Uniform random vectors poorly distinguish rare carry/control functions. Add
zero/one, sparse and dense vectors without knowing an ECO, bus, or output.
Every proposed pair still goes through the independent-cut prover.
"""
from collections import defaultdict
import random

from .common import require

RULE = 'bounded_sparse_dense_candidates_v1'


def inputs(names, *, budget=4096, seed=73129):
    names = sorted(names)
    require(len(names) == len(set(names)) and budget >= 258, 'invalid candidate sample domain')
    rng = random.Random(seed)
    n = len(names)
    one = (1 << n) - 1
    vectors = [0, one]
    # Reserve independent random vectors even when the interface exceeds the
    # deterministic-pattern budget. Never enumerate exponentially many inputs.
    basis_count = min(n, (budget - 258) // 2)
    for i in range(basis_count):
        bit = (i * n) // basis_count
        vectors.extend((1 << bit, one ^ (1 << bit)))
    pair_count = min(n * (n - 1) // 2, (budget - 256 - len(vectors)) // 2)
    # Sample distinct pair indices in bounded work, without allocating n**2
    # combinations. Invert triangular indexing with integer arithmetic.
    from math import isqrt
    for pair in rng.sample(range(n * (n - 1) // 2), pair_count):
        high = (1 + isqrt(1 + 8 * pair)) // 2
        low = pair - high * (high - 1) // 2
        value = (1 << high) | (1 << low)
        vectors.extend((value, one ^ value))
    vectors.extend(rng.getrandbits(n) for _ in range(256))
    values = {name: sum(((v >> i) & 1) << j for j, v in enumerate(vectors))
              for i, name in enumerate(names)}
    return values, (1 << len(vectors)) - 1, dict(rule=RULE, vectors=len(vectors),
        budget=budget, inputs=n, sparse_dense_pairs=pair_count, proof=False)


def configure(engine, samples=None):
    samples = samples or inputs(engine.first.pis)
    values, engine.mask, summary = samples
    require(set(values) == set(engine.first.pis) == set(engine.final.pis),
            'candidate sample input interface differs')
    engine.sa = engine.first.values(engine.first.order, values, engine.mask)
    engine.sb = engine.final.values(engine.final.order, values, engine.mask)
    engine.sb[None] = 0
    engine.candidates = defaultdict(list)
    for name in engine.final.order:
        value = engine.sb[name]
        engine.candidates[min(value, value ^ engine.mask)].append(name)
    engine.candidates[0].insert(0, None)
    engine.candidate_summary = {**summary,
        'largest_bucket': max(map(len, engine.candidates.values()), default=0)}


def unique(engine, name, limit=32):
    """Spend the cap on distinct proved functions, not 32 aliases of one gate."""
    sig = engine.sa[name]
    candidates = engine.candidates.get(min(sig, sig ^ engine.mask), ())
    seen = set()
    for target in candidates:
        phase = int(sig != engine.sb[target])
        signed = engine.classes.find(engine.b[target]) ^ phase
        if signed in seen:
            continue
        seen.add(signed)
        yield target, phase
        if len(seen) >= limit:
            break
