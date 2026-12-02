# pairwise-rtl-layout-mirror

## 领域

应用开发

## 主题

从右到左布局镜像

## 说明

方向按段落判定、数字按强 LTR 隔离、图标按可镜像标记。

## 目录

- `mobile/__init__.py`
- `mobile/rtlmirror.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_rtlmirror.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
