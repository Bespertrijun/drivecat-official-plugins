"""重命名插件模板 CRUD 路由测试（devrt stubs + FastAPI TestClient，不依赖宿主）。"""
import asyncio
import importlib.util
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from devrt import stubs  # noqa: E402

# 宿主运行时提供 loguru；测试环境未装时用标准 logging 顶替
_loguru_stub = types.ModuleType('loguru')
_loguru_stub.logger = logging.getLogger('test.rename')
sys.modules.setdefault('loguru', _loguru_stub)

# 与 devrt.server 相同的 SDK 注入，不需要宿主代码
sys.modules.setdefault('app', types.ModuleType('app'))
sys.modules.setdefault('app.plugin', types.ModuleType('app.plugin'))
sys.modules['app.plugin.base'] = stubs
spec = importlib.util.spec_from_file_location('rename_plugin_test', ROOT / 'plugins/rename/main.py')
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)

RULES = [{'type': 'case', 'params': {'case_type': 'lower'}}]


class TemplateApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        app = FastAPI()
        context = stubs.PluginContext('rename-test', ['fs.read', 'fs.write'], app,
                                      self.temp.name, logging.getLogger(__name__), None)
        context.hooks = MagicMock()
        asyncio.run(plugin.RenamePlugin().on_load(context))
        self.client = TestClient(app)
        self.prefix = '/api/plugins/rename-test/rename/templates'

    def names(self):
        response = self.client.get(self.prefix)
        self.assertEqual(response.status_code, 200)
        return [t['name'] for t in response.json()['templates']]

    def save(self, name):
        response = self.client.post(self.prefix, json={'name': name, 'rules': RULES})
        self.assertEqual(response.status_code, 200)

    def test_delete_template_whose_name_contains_slash(self):
        # 前端用 encodeURIComponent，"/" 编码成 %2F
        for name in ['动漫/去前缀', 'a/b/c']:
            self.save(name)
            self.save('keep')
            response = self.client.delete(self.prefix + '/' + name.replace('/', '%2F'))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.names(), ['keep'])

    def test_delete_plain_name_still_works(self):
        self.save('alpha')
        self.save('beta')
        response = self.client.delete(self.prefix + '/alpha')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.names(), ['beta'])

    def test_save_same_name_overwrites_and_moves_to_end(self):
        # 前端本地先更新列表时依赖这一语义（同名删旧、追加末尾）
        self.save('alpha')
        self.save('beta')
        self.save('alpha')
        self.assertEqual(self.names(), ['beta', 'alpha'])


if __name__ == '__main__':
    unittest.main()
