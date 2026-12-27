# MOC 聚类算法评估脚本（Louvain Verify）

验证 GitHub issue [#710](https://github.com/zhuxixi/jfox/issues/710) 的 MOC 聚类升级方案：用扁平的互为近邻图（mutual-kNN）+ 可调分辨率 Louvain 替代生产代码中的全局相似度阈值图，并以知识库中已有的 `structure` 笔记（MOC）为标准答案对比新旧算法的分组质量。

## 脚本定位

脚本内联保留一份 #710 之前的旧版「阈值图 + Louvain」实现（`legacy_threshold_clusters`），仅作为 before/after 对照基线；新方案直接调用生产函数 `jfox.moc.cluster.find_clusters()` 与 `build_knn_graph()`。脚本严格只读，不重启 daemon，也不修改任何笔记或索引。

互为近邻建图让每篇笔记仅与「互相进入对方相似度前 `k` 名」的邻居建边，缓解知识库内不同主题疏密不均和跨向量模型阈值失效的问题；分组粗细由 Louvain 的 `resolution` 参数直接控制。

## 快速开始

在项目根目录运行当前知识库的对比：

```bash
uv run python scripts/louvain_verify.py
```

扫描多组 `k` 与 `resolution`，或叠加全库相似度百分位下限：

```bash
uv run python scripts/louvain_verify.py --ks 10,15,20 --resolutions 1.0,1.5,2.0,3.0
uv run python scripts/louvain_verify.py --min-sim-percentiles none,90 --show-titles 10
```

指定其他已配置知识库（只读）：

```bash
uv run python scripts/louvain_verify.py --kb jfox
```

## 输出说明

脚本输出知识库概览与固定宽度对比表，包含以下列：

| 列名 | 含义 |
|------|------|
| `clusters` | 成员数达到 `--min-size` 的扁平社区数 |
| `max` | 最大社区的成员数 |
| `over` | 超过 `--max-size` 护栏（默认 150）的社区数 |
| `orphan` | 未落入合格社区的语义孤儿占比 |
| `stab` | 种子稳定性：seed `43-46` 分别与 `seed=42` 划分之间的平均 ARI（`--no-stability` 可跳过） |
| `P` / `R` / `F1` | 仅在「至少属于一个 MOC」的笔记对上计算的成对精确率、召回率与 F1 |
| `ARI` | 仅在「恰好属于一个 MOC」的笔记上计算的 Adjusted Rand Index |

## 参数说明

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--kb` | 当前 | 知识库名称 |
| `--threshold` | `0.75` | 旧阈值基线的建边阈值 |
| `--legacy-resolution` | `1.0` | 旧阈值基线的 Louvain 分辨率 |
| `--ks` | `15` | 新算法扫描的互为近邻数列表（逗号分隔） |
| `--resolutions` | `1.0,1.5,2.0,3.0` | 新算法扫描的 Louvain 分辨率列表（逗号分隔） |
| `--min-sim-percentiles` | `none` | 相似度百分位下限列表（`none` 表示不设下限） |
| `--link-weights` | `0,0.5` | 活跃 `permanent ↔ permanent` 显式链接融合权重列表（`0` 表示纯语义 mKNN，#732） |
| `--min-size` | `3` | 最小社区规模 |
| `--max-size` | `150` | 统计 `over` 列的 MOC 规模护栏参考值 |
| `--no-stability` | `false` | 跳过多 seed 稳定性重跑以加快扫描 |
| `--show-titles` | `0` | 打印最佳 F1 参数下前 N 个簇的标题样本 |

## 标定快照（2026-12-26，default 库 1140 篇永久笔记 / 14 个 MOC 覆盖 382 篇）

在 #710 评估中，旧阈值算法（`threshold=0.75, res=1.0`）产出 24 个簇、最大簇 212、孤儿率 42.3%、成对 F1 `0.443`、单归属 ARI `0.317`；生产默认互为近邻参数（`k=15, res=1.0`）产出 19 个簇、最大簇 138、孤儿率 2.5%、种子稳定性 `0.817`、成对 F1 `0.580`、单归属 ARI `0.544`。这些数据随知识库演化会变化，仅作为设计标定背景，不作为硬编码测试断言。

## 依赖与相关资源

- NetworkX >= 3.0 与 NumPy（已在 `pyproject.toml` 依赖中；ARI 为纯 NumPy 实现，不依赖 `scikit-learn`）
- [#710 - MOC 聚类改用互为近邻图 + 可调分辨率](https://github.com/zhuxixi/jfox/issues/710)
- [#439 - Louvain 替换连通分量历史提案](https://github.com/zhuxixi/jfox/issues/439)
