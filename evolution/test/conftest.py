# pytest 兼容：让 `import test_helpers`（顶层导入）在 pytest 下也能找到同目录模块。
# unittest discover -s evolution/test -t evolution/test 不需要它（那种方式本就把本目录加入 sys.path）。
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
