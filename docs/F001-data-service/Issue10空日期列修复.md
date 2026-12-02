# Issue #10：全空日期列导致参考资料刷新失败

记录日期：2026-12-02，修复版本：v0.2.2。对应 [追加反馈](https://github.com/huguozhen/strat-hive/issues/10#issuecomment-7335195734)。

## 复现与定位

v0.2.1 执行不指定证券的日线同步时，刷新参考资料失败：

```text
datatypes of join keys don't match - `delist_date`: null on left
does not match `delist_date`: date on right
```

在固定 CNEquity 0.25.0 / `dd6881ad…` 隔离环境创建临时空库，写入 `delist_date=None` 的证券资料后再次写入，即可复现。调用栈落在 StratHive `Backend.put()` 的不变数据比较：Polars 将来源全空列推断为 `Null`，持久化读取则按声明返回 `Date`，直接按各字段做 anti-join 触发类型不匹配。首次写入和跳过参考资料刷新的 retry-only 因此可能成功。这个错误来自 StratHive 的比较层，不能据此判断用户 Parquet 损坏或 CNEquity 的按证券关联有问题。

## 修改

比较之前，仅将输入中 `Null` 类型的全空列转换为历史库声明的对应类型。已有非空字段不做宽松转换，保留价格精度；非法非空日期仍报错。不变参考资料继续跳过发布，真实日期修订及改回空值均可入库。

不变更历史库格式、CNEquity 版本或 Core 依赖。升级主包后沿用原组件环境与历史库，无需重新采集或重建。升级后可直接续跑原同步命令。

## 验证

- 修复前，临时真实库的第二次证券资料写入、连续两次 `reference()` 均复现反馈中的 Null/Date 错误。
- `scripts/history/verify.py` 新增全空日期重复刷新、日期与空值互相修订、非法非空日期拒绝发布，以及不指定证券的限量同步：实际经过参考资料刷新、规划、抓取和写入。来源响应由离线夹具替代，存储使用真实 DuckLake/Parquet。
- 既有真实存储检查继续验证十进制精度、不变抓取幂等、覆盖、复权、聚合、导出、修订与维护；`verify_evidence.py` 继续检查停牌证据分类。
- Linux release 工作流在独立组件安装后运行上述两套离线检查，覆盖此前显式证券样本跳过的参考资料刷新路径。普通 PR 测试保持轻依赖。

本地已完成真实存储 22 项离线检查（固定版本隔离环境）和 Release 保留规则 11 项测试。

没有访问用户生产历史库，也没有重新执行全市场采集。离线回归验证不代表上游实时可用性或全市场覆盖率。

## Release 保留

新增发布后保留工作流，按发布时间保留最近 3 个稳定正式 Release，删除更早的 Release 对象及附件；保留所有 Git 标签。`scripts/releases/retain.py` 默认只读规划，显式 `--apply` 才删除，并在删除前复核 Latest 和待删版本状态。草稿、预发布及非正式版本标签不参与。普通测试覆盖排序、分页、只读模式、删除范围及状态变化时中止。
