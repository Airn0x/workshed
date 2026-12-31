"""Keys and passwords for the tests, drawn by lot while they run: none stands in a file, and none was ever anybody's."""
import random
import string

LETTERS, HEX = string.ascii_letters + string.digits, "0123456789abcdef"


def made(size, signs=LETTERS, seed=5):
    """The same in every run."""
    return "".join(random.Random(seed).choices(signs, k=size))


WORD = made(5) + "#7" + made(5, seed=6)
