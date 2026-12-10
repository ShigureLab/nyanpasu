## Nyanpasu 审查看板

**审查状态：** 🔎 审查中

**审查版本：** 08fddfb07ac564f87c3d6a3391955f063bd003b0

**目标分支：** main

Relax &#35;961 历史回放，比较 Session 收尾路径、Relax CLI 选项和集中注册的环境变量。

### 审查重点

#### 用户接口

- CLI 选项变更：
   - <code>&#45;&#45;agentic&#45;session&#45;lifecycle</code>：注册项移除（action&#61;&#34;store&#95;true&#34;，default&#61;false）。此处仅比较静态声明，运行时注入的选项未计入。 <a href="https://github.com/redai-studio/Relax/blob/3ae53d814f0470fb8198df52eca3d36d6ff4632c/relax/utils/arguments.py#L1837"><span>依据</span></a>
- 环境变量变更：
   - <code>RELAX&#95;QWEN&#95;ROUTED&#95;FP32&#95;REDUCE</code>：注册项移除（default&#61;false，propagate&#61;false，type&#61;&#34;bool&#34;） <a href="https://github.com/redai-studio/Relax/blob/3ae53d814f0470fb8198df52eca3d36d6ff4632c/relax/utils/env.py#L405"><span>依据</span></a>
   - <code>RELAX&#95;REPLAY&#95;RAY&#95;ADDRESS</code>：注册项移除（default&#61;&#34;&#34;，propagate&#61;false，type&#61;&#34;str&#34;） <a href="https://github.com/redai-studio/Relax/blob/3ae53d814f0470fb8198df52eca3d36d6ff4632c/relax/utils/env.py#L208"><span>依据</span></a>

#### 架构与模块关系

- Session 收尾从 close&#95;session 改为 release&#95;routing&#95;key 后跳过了 worker 枚举和关闭，请核对 session&#95;least&#95;load 分支是否仍要求 Router 的 POST &#47;session&#95;routes&#47;close 返回 sealed&#61;true。 <a href="https://github.com/redai-studio/Relax/blob/08fddfb07ac564f87c3d6a3391955f063bd003b0/relax/agentic/pipeline/runtime.py#L908-L926"><span>https&#58;&#47;&#47;github&#46;com&#47;redai&#45;studio&#47;Relax&#47;blob&#47;08fddfb07ac564f87c3d6a3391955f063bd003b0&#47;relax&#47;agentic&#47;pipeline&#47;runtime&#46;py&#35;L908&#45;L926</span></a>

<img src="session&#45;release&#46;png" alt="session&#45;release">

#### 相似 PR

尚未完成相似 PR 检索。

<table>
<thead>
<tr><th>审查阶段</th><th>进度</th><th>范围与结果</th></tr>
</thead>
<tbody>
<tr>
<td nowrap valign="top">常规审查</td>
<td nowrap valign="top">🔎 进行中</td>
<td valign="top">已比对 Session 收尾路径、CLI 选项和 Envs 注册声明。</td>
</tr>
<tr>
<td nowrap valign="top">深度审查</td>
<td nowrap valign="top">⏳ 待开始</td>
<td valign="top">本地投影回放仅覆盖上述范围。</td>
</tr>
</tbody>
</table>

尚无已确认的问题记录；这不代表审查通过。

<div align="right">
<sup>Powered by <a href="https://github.com/ShigureLab/nyanpasu"><span>Nyanpasu</span></a> with GitHub Next Projections 0&#46;4&#46;0 · 本地回放预览</sup>
</div>
