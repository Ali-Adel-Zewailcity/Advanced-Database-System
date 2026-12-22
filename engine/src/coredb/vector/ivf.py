"""Deterministic spherical k-means inverted file with full-vector reranking."""

from math import sumprod, hypot
from random import Random

from . import topk


class IVF:
    def __init__(self, records, lists=12, iterations=5):
        if lists < 1 or iterations < 1:
            raise ValueError("positive list count and iterations required")
        rows = list(records)
        self.centers = [v for _, v in Random(42).sample(rows, min(lists, len(rows)))]
        for step in range(iterations + 1):
            self.buckets = [[] for _ in self.centers]
            for key, v in rows:
                nearest = max(
                    range(len(self.centers)), key=lambda i: sumprod(v, self.centers[i])
                )
                self.buckets[nearest].append((key, v))
            if step == iterations:
                break
            for i, bucket in enumerate(self.buckets):
                if bucket:
                    sums = tuple(map(sum, zip(*(v for _, v in bucket))))
                    length = hypot(*sums)
                    if length:
                        self.centers[i] = tuple(x / length for x in sums)

    def search(self, query, k, probes, eligible):
        if type(probes) is not int or probes < 1:
            raise ValueError("positive integer probes required")
        ordered = topk(enumerate(self.centers), query, max(1, len(self.centers)))
        candidates = []
        for visited, (i, _) in enumerate(ordered, 1):
            candidates.extend(
                (key, v)
                for key, v in self.buckets[i]
                if eligible is None or key in eligible
            )
            if visited >= probes and len(candidates) >= k:
                break
        return topk(candidates, query, k)
