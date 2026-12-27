"""Says on the pull request which test failed on which Android, without having to open the log."""
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ran = 0
for file in Path('app/build/outputs/androidTest-results').rglob('*.xml'):
    for case in ET.parse(file).iter('testcase'):
        ran += 1
        for problem in (*case.findall('failure'), *case.findall('error')):
            text = ' | '.join((problem.text or '').strip().splitlines()[:6])[:900]
            print(f'::error title=Android API {sys.argv[1]}: {case.get("name")}::{text}')
print(f'::notice title=Android API {sys.argv[1]}::{ran} tests ran on the emulator')
