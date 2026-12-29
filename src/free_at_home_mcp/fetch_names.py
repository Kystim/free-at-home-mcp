"""Get the translated names of devices, functions and parameters from your own SysAP.

The names belong to the maker of the web app, so they are not part of this project. Without them
everything works with the English names from the configuration. Only the address is taken from the
login file. Run:
free-at-home-fetch-names de
"""

import argparse
import re
import sys
import urllib.request

from .model import NAMES_FILE
from .sysap import Config, FahError

# A table is this mark, the number of entries, then per entry: id, length, UTF-8 text.
MARK = b"\xaf\xeb\xbe\xfa\x01\x00\x00\x00"
# The name with the id 1 (switch actuator) tells the language of a table.
LANGUAGES = {
    "pt": "Atuador de comutação", "sv": "Kopplingsmanöverdon", "nb": "Bryteraktuator",
    "cs": "spínací ovladač", "zh": "开关执行器", "es": "Actuador Interruptor",
    "tr": "Anahtarlama aktüatörü", "nl": "Schakelaktor", "fr": "Actionneur de commutation",
    "pl": "Aktor przełączający", "de": "Schaltaktor", "en": "Switch actuator",
    "da": "Omskifteraktuator", "fi": "Kytkennänohjain", "it": "Attuatore di commutazione"}


def read_table(data, start):
    """The table whose mark begins at start, or {} if it is something else."""
    number = lambda at, size: int.from_bytes(data[at:at + size], "little")  # noqa: E731
    pos, names = start + len(MARK) + 4, {}
    for _ in range(number(pos - 4, 4)):
        key, length = number(pos, 2), number(pos + 2, 2)
        raw = data[pos + 4:pos + 4 + length]
        if key in names or len(raw) < length:
            return {}
        try:
            names[key] = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {}
        pos += 4 + length
    return names


def find_names(data, language):
    for match in re.finditer(re.escape(MARK), data):
        names = read_table(data, match.start())
        if names.get(1) == LANGUAGES[language]:
            return names
    raise FahError(f"no {language} names found, this firmware stores them differently")


def download(host, timeout=300):
    def get(path):
        try:
            with urllib.request.urlopen(f"{host}/{path}", timeout=timeout) as answer:
                return answer.read()
        except OSError as e:
            raise FahError(f"cannot load {host}/{path}: {e}") from None
    program = re.search(rb"fah\.[0-9a-f]+\.wasm", get("fah.js"))
    if not program:
        raise FahError("the web app of this firmware is built differently")
    return get(program[0].decode())


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("language", choices=sorted(LANGUAGES))
    language = parser.parse_args().language
    try:
        names = find_names(download(Config.load().host), language)
    except FahError as e:
        sys.exit(str(e))
    lines = [f"{key:04X}\t{' '.join(text.split())}\n" for key, text in sorted(names.items())]
    NAMES_FILE.write_text("# Names by nameId, from the web app of your SysAP\n" + "".join(lines),
                          encoding="utf-8")
    print(f"{len(lines)} names saved to {NAMES_FILE}. Restart the MCP server to use them.")


if __name__ == "__main__":
    main()
