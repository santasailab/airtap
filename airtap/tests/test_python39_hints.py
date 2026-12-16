"""The simulator and the charger's link run on the Python a Mac ships with (3.9), which cannot evaluate `X | None`.

CI runs 3.13, the Pi's version, so it never sees that failure: this reads the hints instead. The hardware agent under
`airtap/hardware/` needs 3.11 or later and is not held to this.
"""

import ast
import pathlib
import unittest

PACKAGE = pathlib.Path(__file__).resolve().parents[1] / "charger"


def union_hints(tree):
    """Line numbers of `X | Y` inside a variable, argument or return hint."""
    for node in ast.walk(tree):
        hints = []
        if isinstance(node, ast.AnnAssign):
            hints.append(node.annotation)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            named = args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg]
            hints += [arg.annotation for arg in named if arg is not None]
            hints.append(node.returns)
        for hint in hints:
            if hint is None:
                continue
            for part in ast.walk(hint):
                if isinstance(part, ast.BinOp) and isinstance(part.op, ast.BitOr):
                    yield part.lineno


class Python39Hints(unittest.TestCase):
    def test_device_package_spells_optional_hints_the_old_way(self):
        found = []
        for path in sorted(PACKAGE.glob("*.py")):
            found += [f"{path.name}:{line}" for line in union_hints(ast.parse(path.read_text()))]
        self.assertEqual(found, [], "Write Optional[...] or Union[...] here: Python 3.9 cannot evaluate `X | None`")


if __name__ == "__main__":
    unittest.main()
