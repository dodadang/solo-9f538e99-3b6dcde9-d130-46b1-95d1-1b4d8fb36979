import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 测试期间归档根目录单独放在临时目录，避免污染仓库。
os.environ["ARCHIVE_ROOT"] = tempfile.mkdtemp(prefix="drill-archive-")
