# Tenon-ci

本仓库托管 [kernel](https://git.xiling.dev/Tenon/kernel) 的检查与只读评审。开发者在源码根目录执行 `./verify`，无需安装本仓库或配置平台账号。

| 触发方式 | 执行内容 |
| --- | --- |
| `ci` | 校验 PR 提交或队列合并树，分别运行 `./verify check`、`./verify interop` 和 `./verify formal`，并检查两插件的千次调用 |
| `review` | 从公开 Git 对象读取差异、调用关系和测试。不执行 PR 代码，输出绑定提交、基线和本轮请求的评审结果 |
| `main` | 复核已发布提交，在空白 Cargo 缓存中从同一 [源仓库](https://git.xiling.dev/Tenon/kernel) 按提交号拉取依赖，验证独立使用方 |

源码选取和最终评审均使用 `deepseek-flash`，显式开启推理模式，强度为 `high`。模型先从仓库索引选择相关实现、调用方或测试，再结合实际源码给出结论。脚本确认两轮均已推理，校验变更覆盖范围和引用行号，结果不完整时停止评审。

只有受保护的主分支可访问评审环境。运行测试的作业没有评审凭据。这里不保存源仓库的写入凭据，也不执行合并。

联调作业从被测提交导出源码，预取锁定的依赖，再从解压目录离线运行动态库和 Cordis 对照。源码目录不带 Git 元数据，构建输出写到独立目录。

本机中转服务负责快进同步[公开镜像](https://github.com/zyw02/Tenon)并核对提交号。独立使用方只从源仓库拉取底座。涉及验证流程的评审会读取被测版本的完整 `verify` 和 `verification/suites.sh`，核对具体调用与参数。

## 维护

- `checkout.sh` 校验来源、提交和合并树，`source-policy.sh` 检查源码目录及验证入口。工具版本与下载校验值见 `setup.sh`。
- 修改源码中的 `verify`、`verification/suites.sh` 或 `verification/check_layout.py` 时，先在此仓评审并增补对应的 `sha256sum` 记录。旧版本完成切换后再移除其记录。
- 控制分支更新后，维护者需要核对并更新合并端信任的提交号。仅来自该版本、对应本轮请求且完整通过的检查可用于合并。
