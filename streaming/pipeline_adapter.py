"""Zero-edit bridge from WindowBuffer DataFrames to core/step2_process_mining.py."""

from __future__ import annotations

from typing import Dict

from core.step2_process_mining import ProcessMiner
from streaming.schemas import ActivityCount, WindowMetrics, WindowSnapshotResponse
from streaming.window_buffer import WindowFrame


def _edge_key(source: str, target: str) -> str:
    return f"{source} -> {target}"


class Step2PipelineAdapter:
    """Runs core ProcessMiner on in-memory WindowFrames and emits safe JSON artifacts."""

    def evaluate_window(
        self, frame: WindowFrame, min_edge_count: int = 1
    ) -> WindowSnapshotResponse:
        if min_edge_count < 1:
            raise ValueError("min_edge_count must be >= 1")

        window_start = frame.window_start.isoformat() if frame.window_start else None
        window_end = frame.window_end.isoformat() if frame.window_end else None

        # Guard empty windows (core/step2 calculate_process_metrics divides by num_cases)
        if frame.event_count == 0 or frame.df.empty:
            return WindowSnapshotResponse(
                status="empty",
                window_mode=frame.window_mode,
                time_basis=frame.time_basis,
                min_edge_count=min_edge_count,
                suppressed_edges=0,
                window_start=window_start,
                window_end=window_end,
                metrics=WindowMetrics(),
            )

        miner = ProcessMiner()
        miner.create_event_log(frame.df)
        raw_dfg, raw_starts, raw_ends = miner.discover_dfg()
        raw_perf_dfg = miner.discover_performance_dfg()
        matrix_df = miner.create_process_matrix()
        raw_metrics = miner.calculate_process_metrics()

        # Apply configurable k-threshold edge suppression (Trade-off #2)
        kept_edges = {
            edge: int(count)
            for edge, count in raw_dfg.items()
            if int(count) >= min_edge_count
        }
        suppressed_edges = len(raw_dfg) - len(kept_edges)

        dfg_frequency: Dict[str, int] = {
            _edge_key(src, dst): count
            for (src, dst), count in sorted(kept_edges.items())
        }
        dfg_performance_hours: Dict[str, float] = {
            _edge_key(src, dst): float(raw_perf_dfg[(src, dst)])
            for (src, dst) in sorted(kept_edges.keys())
            if (src, dst) in raw_perf_dfg
        }

        # Zero out suppressed cells in process_matrix so rare transitions cannot leak
        process_matrix: Dict[str, Dict[str, int]] = {}
        for row_act in matrix_df.index:
            row_key = str(row_act)
            process_matrix[row_key] = {}
            for col_act in matrix_df.columns:
                val = int(matrix_df.loc[row_act, col_act])
                process_matrix[row_key][str(col_act)] = val if val >= min_edge_count else 0

        start_activities = {str(k): int(v) for k, v in sorted(raw_starts.items())}
        end_activities = {str(k): int(v) for k, v in sorted(raw_ends.items())}

        top_activities = [
            ActivityCount(activity=str(item["activity"]), count=int(item["count"]))
            for item in raw_metrics.get("top_5_activities", [])
        ]
        metrics = WindowMetrics(
            num_cases=int(raw_metrics["num_cases"]),
            total_events=int(raw_metrics["total_events"]),
            num_activities=int(raw_metrics["num_activities"]),
            avg_events_per_case=float(raw_metrics["avg_events_per_case"]),
            avg_case_duration_hours=(
                float(raw_metrics["avg_case_duration_hours"])
                if "avg_case_duration_hours" in raw_metrics
                else None
            ),
            median_case_duration_hours=(
                float(raw_metrics["median_case_duration_hours"])
                if "median_case_duration_hours" in raw_metrics
                else None
            ),
            min_case_duration_hours=(
                float(raw_metrics["min_case_duration_hours"])
                if "min_case_duration_hours" in raw_metrics
                else None
            ),
            max_case_duration_hours=(
                float(raw_metrics["max_case_duration_hours"])
                if "max_case_duration_hours" in raw_metrics
                else None
            ),
            top_5_activities=top_activities,
        )

        return WindowSnapshotResponse(
            status="ok",
            window_mode=frame.window_mode,
            time_basis=frame.time_basis,
            min_edge_count=min_edge_count,
            suppressed_edges=suppressed_edges,
            window_start=window_start,
            window_end=window_end,
            dfg_frequency=dfg_frequency,
            dfg_performance_hours=dfg_performance_hours,
            start_activities=start_activities,
            end_activities=end_activities,
            process_matrix=process_matrix,
            metrics=metrics,
        )