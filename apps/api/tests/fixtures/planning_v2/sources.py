# Planning-v2 journey fixtures: programs that drive the maintained Python
# tool doors. Data only: the maintained decoder and admission doors read
# these payloads; nothing here is asserted as an outcome.  # rayloc:ignore
KEYERROR_PROGRAM = (
    "import csv\n"
    "values = {'count': 1}\n"
    "print(values['temperature'])\n"
)
CONSUMER_PROGRAM = "print(open('observations.csv').read())\n"
LISTING_NAME_ONLY_PROGRAM = "print('observations.csv')\n"
KEYERROR_STDERR = (
    "Traceback (most recent call last):\n"
    "  File \"main.py\", line 3, in <module>\n"
    "KeyError: 'temperature'\n"
)
KEYERROR_V2_PROGRAM = (
    "values = {'count': 2}\n"
    "print(values['temperature'])\n"
)
CHART_PROGRAM = (
    "import csv, json, os\n"
    "rows = list(csv.DictReader(open(os.environ['OPENSHIP_INPUT_DIR'] + '/observations.csv')))\n"
    "mean = sum(float(r['temperature']) for r in rows) / len(rows)\n"
    "json.dump({'mean': mean}, open(os.environ['OPENSHIP_OUTPUT_DIR'] + '/averages.json', 'w'))\n"
    "open(os.environ['OPENSHIP_OUTPUT_DIR'] + '/chart.png', 'wb').write(bytes(range(64)))\n"
)
WRONG_MEAN_PROGRAM = (
    "import json, os\n"
    "json.dump({'mean': 5.5}, open(os.environ['OPENSHIP_OUTPUT_DIR'] + '/averages.json', 'w'))\n"
)
WRONG_MEAN_CLAIM_BYTES = b'{"mean": 5.5}'
#: A second wrong-mean program: distinct bytes, so the maintained capture door
#: is never asked for an identical source twice (the 19B 1b gate stays open).
WRONG_MEAN_V2_PROGRAM = (
    "import json, os\n"
    "claims = {'mean': 5.75}\n"
    "json.dump(claims, open(os.environ['OPENSHIP_OUTPUT_DIR'] + '/averages.json', 'w'))\n"
)
WRONG_MEAN_V2_CLAIM_BYTES = b'{"mean": 5.75}'
