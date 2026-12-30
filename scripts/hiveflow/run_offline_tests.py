"""本机与CI共用的HiveFlow标准库测试入口。"""
import sys
import unittest
from pathlib import Path


def main():
    directory = Path(__file__).resolve().parent / 'tests'
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for path in sorted(directory.glob('test_*.py')):
        if path.name == 'test_app_server.py':
            print('test_app_server.py未运行。请按hermes-203/HERMES-APP-SERVER.md在隔离的Hermes环境单独验证。',
                  flush=True)
            continue
        tests = loader.discover(str(directory), pattern=path.name)
        if not tests.countTestCases():
            raise SystemExit(f'{path.name}未发现任何unittest用例')
        suite.addTests(tests)
    if not suite.countTestCases():
        raise SystemExit('未发现HiveFlow离线用例')
    result = unittest.TextTestRunner(buffer=True).run(suite)
    return 0 if result.testsRun and result.wasSuccessful() else 1


if __name__ == '__main__':
    sys.exit(main())
