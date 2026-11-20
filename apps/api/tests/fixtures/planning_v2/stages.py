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
