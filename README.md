# pairwise-ime-candidate-anchor

## 领域

应用开发

## 主题

输入法候选框定位

## 说明

位置按光标、层级按置顶、屏幕按活动。

## 目录

- `desktop/__init__.py`
- `desktop/imeanchor.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_imeanchor.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
