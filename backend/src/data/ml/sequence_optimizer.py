"""Exact HiGHS ATSP and simulated-annealing sequence optimizer for DJ set ordering."""

from __future__ import annotations

import math
from collections.abc import Sequence

import networkx as nx
import numpy as np
from networkx.algorithms.approximation import simulated_annealing_tsp
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

from domain.interfaces.ml_algorithms import ISequenceOptimizer

DEFAULT_EXACT_MAX_NODES = 45


class SciPySequenceOptimizer(ISequenceOptimizer):
    """Solves an asymmetric open Hamiltonian path using HiGHS MILP (<=45) or NetworkX SA (>45)."""

    def __init__(
        self,
        *,
        exact_max_nodes: int = DEFAULT_EXACT_MAX_NODES,
        sa_seed: int = 0,
    ) -> None:
        if exact_max_nodes < 2:
            raise ValueError("exact_max_nodes must be at least 2")
        self._exact_max_nodes = exact_max_nodes
        self._sa_seed = sa_seed

    def optimize(
        self,
        score_matrix: Sequence[Sequence[float]],
        *,
        lock_first: bool = False,
    ) -> tuple[int, ...]:
        """Return a permutation of ``0..N-1`` maximizing total adjacent transition score."""
        n = len(score_matrix)
        if n == 0:
            return ()
        if any(len(row) != n for row in score_matrix):
            raise ValueError("score_matrix must be square")
        if n == 1:
            return (0,)

        scores = np.zeros((n, n), dtype=np.float64)
        for i, row in enumerate(score_matrix):
            for j, val in enumerate(row):
                if i != j:
                    fval = float(val)
                    scores[i, j] = fval if math.isfinite(fval) else 0.0

        if n == 2:
            if lock_first:
                return (0, 1)
            return (0, 1) if scores[0, 1] >= scores[1, 0] else (1, 0)

        if n <= self._exact_max_nodes:
            exact = self._solve_exact_milp(scores, lock_first=lock_first)
            if exact is not None:
                return exact

        return self._solve_simulated_annealing(scores, lock_first=lock_first)

    def _solve_exact_milp(
        self,
        scores: np.ndarray,
        *,
        lock_first: bool,
    ) -> tuple[int, ...] | None:
        """Exact MTZ Asymmetric Open Hamiltonian Path via ``scipy.optimize.milp`` (HiGHS)."""
        n = int(scores.shape[0])
        dummy = n
        total_nodes = n + 1

        # Build directed edge index map for (i, j), i != j in 0..n
        edges: list[tuple[int, int]] = []
        edge_index: dict[tuple[int, int], int] = {}
        for i in range(total_nodes):
            for j in range(total_nodes):
                if i == j:
                    continue
                idx = len(edges)
                edges.append((i, j))
                edge_index[(i, j)] = idx

        num_edges = len(edges)
        # Continuous MTZ position variables u_0 .. u_{n-1} in [1, n]
        u_offset = num_edges
        num_vars = num_edges + n

        c = np.zeros(num_vars, dtype=np.float64)
        lb = np.zeros(num_vars, dtype=np.float64)
        ub = np.ones(num_vars, dtype=np.float64)
        integrality = np.zeros(num_vars, dtype=np.int8)
        integrality[:num_edges] = 1  # binary edge variables

        for idx, (i, j) in enumerate(edges):
            if i < n and j < n:
                # milp minimizes c^T x; negate scores to maximize transition sum
                c[idx] = -scores[i, j]
            elif i == dummy and lock_first:
                if j == 0:
                    lb[idx] = 1.0
                    ub[idx] = 1.0
                else:
                    ub[idx] = 0.0

        for i in range(n):
            lb[u_offset + i] = 1.0
            ub[u_offset + i] = 1.0 if (lock_first and i == 0) else float(n)

        row_ids: list[int] = []
        col_ids: list[int] = []
        vals: list[float] = []
        b_l: list[float] = []
        b_u: list[float] = []
        constraint_row = 0

        # 1. Out-degree == 1 for every node 0..n
        for i in range(total_nodes):
            for j in range(total_nodes):
                if i != j:
                    row_ids.append(constraint_row)
                    col_ids.append(edge_index[(i, j)])
                    vals.append(1.0)
            b_l.append(1.0)
            b_u.append(1.0)
            constraint_row += 1

        # 2. In-degree == 1 for every node 0..n
        for j in range(total_nodes):
            for i in range(total_nodes):
                if i != j:
                    row_ids.append(constraint_row)
                    col_ids.append(edge_index[(i, j)])
                    vals.append(1.0)
            b_l.append(1.0)
            b_u.append(1.0)
            constraint_row += 1

        # 3. MTZ subtour elimination on real nodes 0..n-1: u_i - u_j + n * x_{i,j} <= n - 1
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                row_ids.extend((constraint_row, constraint_row, constraint_row))
                col_ids.extend((u_offset + i, u_offset + j, edge_index[(i, j)]))
                vals.extend((1.0, -1.0, float(n)))
                b_l.append(-math.inf)
                b_u.append(float(n - 1))
                constraint_row += 1

        matrix = coo_matrix(
            (np.asarray(vals, dtype=np.float64), (row_ids, col_ids)),
            shape=(constraint_row, num_vars),
        ).tocsc()
        constraints = LinearConstraint(
            matrix,
            np.asarray(b_l, dtype=np.float64),
            np.asarray(b_u, dtype=np.float64),
        )
        result = milp(
            c=c,
            integrality=integrality,
            bounds=Bounds(lb, ub),
            constraints=constraints,
        )
        if not result.success or result.x is None:
            return None

        sol = result.x
        next_node: dict[int, int] = {}
        for idx, (i, j) in enumerate(edges):
            if sol[idx] > 0.5:
                next_node[i] = j

        order: list[int] = []
        seen: set[int] = set()
        curr = next_node.get(dummy, -1)
        while 0 <= curr < n and curr not in seen and len(order) < n:
            order.append(curr)
            seen.add(curr)
            curr = next_node.get(curr, -1)

        if len(order) != n:
            return None
        if lock_first and order[0] != 0:
            return None
        return tuple(order)

    def _solve_simulated_annealing(
        self,
        scores: np.ndarray,
        *,
        lock_first: bool,
    ) -> tuple[int, ...]:
        """Fallback for ``N > 45`` via ``networkx`` ``simulated_annealing_tsp`` on ``nx.DiGraph``."""
        n = int(scores.shape[0])
        dummy = n
        greedy = self._greedy_initial_order(scores, lock_first=lock_first)

        off_diag = [
            float(scores[i, j])
            for i in range(n)
            for j in range(n)
            if i != j
        ]
        max_score = max(off_diag, default=0.0)
        min_score = min(off_diag, default=0.0)
        lock_penalty = float((n + 2) * (max_score - min_score + 1000.0))

        graph = nx.DiGraph()
        for i in range(n):
            for j in range(n):
                if i != j:
                    graph.add_edge(i, j, weight=max_score - float(scores[i, j]))
            graph.add_edge(i, dummy, weight=0.0)
            out_w = 0.0 if (not lock_first or i == 0) else lock_penalty
            graph.add_edge(dummy, i, weight=out_w)

        init_cycle = [dummy, *greedy, dummy]
        cycle = simulated_annealing_tsp(
            graph,
            init_cycle=init_cycle,
            weight="weight",
            seed=self._sa_seed,
        )
        ring = list(cycle[:-1])
        if dummy in ring:
            d_pos = ring.index(dummy)
            candidate = tuple(ring[d_pos + 1 :] + ring[:d_pos])
        else:
            candidate = greedy

        if (
            len(candidate) != n
            or set(candidate) != set(range(n))
            or (lock_first and candidate[0] != 0)
        ):
            return greedy

        cand_total = sum(float(scores[candidate[k], candidate[k + 1]]) for k in range(n - 1))
        greedy_total = sum(float(scores[greedy[k], greedy[k + 1]]) for k in range(n - 1))
        return candidate if cand_total >= greedy_total else greedy

    @staticmethod
    def _greedy_initial_order(
        scores: np.ndarray,
        *,
        lock_first: bool,
    ) -> tuple[int, ...]:
        n = int(scores.shape[0])
        starts = (0,) if lock_first else tuple(range(n))
        best_path: tuple[int, ...] = tuple(range(n))
        best_total = -math.inf
        for start in starts:
            path = [start]
            remaining = set(range(n))
            remaining.remove(start)
            while remaining:
                curr = path[-1]
                nxt = max(remaining, key=lambda cand: float(scores[curr, cand]))
                path.append(nxt)
                remaining.remove(nxt)
            total = sum(float(scores[path[k], path[k + 1]]) for k in range(n - 1))
            if total > best_total:
                best_total = total
                best_path = tuple(path)
        return best_path


__all__ = ["DEFAULT_EXACT_MAX_NODES", "SciPySequenceOptimizer"]
