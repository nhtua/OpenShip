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
#: a real, fully decodable PNG the maintained output validator accepts
#: (fixture bytes only: a 4x3 solid-color image, not a deployment chart)
CHART_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x04\x00\x00\x00\x03"
    b"\x08\x02\x00\x00\x00;\x969\x91\x00\x00\x00\x14IDATx\x9cc\xe4\xaa8"
    b"\xc1\x00\x03L\x0cH\x00\x85\x03\x00/\x90\x01P3>m\xab\x00\x00\x00\x00"
    b"IEND\xaeB`\x82"
)
AVERAGES_OK_BYTES = b'{"mean": 17.0}'
KEY_ERROR_STREAM_BYTES = (
    b'{"type":"stderr","text":"Traceback (most recent call last):\\n'
    b'  File \\"main.py\\", line 3, in <module>\\nKeyError: \'temperature\'\\n"}\n'
    b'{"type":"execution_complete","exit_code":1}\n'
)
#: A clean completion wire: the sandbox lists and downloads outputs through
#: the maintained client routes, so the stream only carries the exit.
OK_STREAM_BYTES = b'{"type":"execution_complete","exit_code":0}\n'
CHART_STREAM_BYTES = OK_STREAM_BYTES
WRONG_MEAN_STREAM_BYTES = OK_STREAM_BYTES
