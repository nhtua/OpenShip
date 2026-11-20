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
