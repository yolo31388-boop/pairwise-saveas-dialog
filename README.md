# pairwise-saveas-dialog

## 领域

应用开发

## 主题

另存为对话框与覆盖

## 说明

覆盖按二次确认、权限按前置校验、扩展名按格式校验。

## 目录

- `desktop/__init__.py`
- `desktop/saveas.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_saveas.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
