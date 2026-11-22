# Planning-v2 journey fixtures: staged data bytes exchanged between a
# producer task and a consumer task. Data only: the store and admission
# doors decide what to do with them.  # rayloc:ignore
OBSERVATION_CSV = (
    "station,temperature\n"
    "alpha,12\n"
    "bravo,18\n"
    "charlie,17\n"
    "delta,21\n"
)
OBSERVATION_CSV_BYTES = OBSERVATION_CSV.encode()
AVERAGE_MEAN = 17
CHART_NAME = "chart"
CHART_BYTES = bytes(range(64))
AVERAGES_OK_BYTES = b'{"mean": 17.0}'
KEY_ERROR_STREAM_BYTES = (
    b'{"type":"stderr","text":"Traceback (most recent call last):\\n'
    b'  File \\"main.py\\", line 3, in <module>\\nKeyError: \'temperature\'\\n"}\n'
    b'{"type":"execution_complete","exit_code":1}\n'
)
CHART_STREAM_BYTES = (
    b'{"type":"listing","entries":[{"path":"averages.json"},'
    b'{"path":"chart.png"}]}\n'
    b'{"type":"execution_complete","exit_code":0}\n'
)
WRONG_MEAN_STREAM_BYTES = (
    b'{"type":"listing","entries":[{"path":"averages.json"},'
    b'{"path":"stale-claim.json"}]}\n'
    b'{"type":"execution_complete","exit_code":0}\n'
)
