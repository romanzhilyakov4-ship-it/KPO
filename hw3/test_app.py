import io
import unittest
from zipfile import ZipFile

from analysis_service import check_build


class BuildTests(unittest.TestCase):
    def archive(self, files: dict[str, str]) -> bytes:
        buffer = io.BytesIO()
        with ZipFile(buffer, 'w') as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        return buffer.getvalue()

    def test_python(self):
        self.assertTrue(check_build('main.py', b'print(1)')[0])
        self.assertFalse(check_build('main.py', b'print(')[0])

    def test_empty(self):
        self.assertFalse(check_build('main.py', b'')[0])

    def test_zip(self):
        self.assertTrue(check_build('work.zip', self.archive({'src/main.py': 'print(1)'}))[0])
        self.assertFalse(check_build('work.zip', self.archive({'README.md': 'hello'}))[0])
        self.assertFalse(check_build('work.zip', self.archive({'helper.py': 'x=1'}))[0])
        self.assertFalse(check_build('work.zip', b'not zip')[0])


if __name__ == '__main__':
    unittest.main()
