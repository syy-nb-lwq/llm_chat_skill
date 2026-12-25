// 只展示可验证的阶段与执行结果，不把参数、工具原文或模型内部内容写入进度卡。
const tools = {
  read_file: '读取文件', read_text_file: '读取文本', read_document: '阅读文档',
  read_multiple_files: '读取多个文件', locate_document: '定位文档',
  list_directory: '查看目录', directory_tree: '梳理目录结构', search_files: '查找文件',
  write_file: '写入文件', edit_file: '修改文件', write_script: '保存脚本',
  web_search: '搜索资料', web_fetch: '读取网页', python_exec: '运行 Python 脚本',
  run_subagents: '并行处理子任务', publish_artifact: '整理交付文件',
  create_tool: '创建工具', video: '处理视频', memory_search: '检索历史记录',
}
const stopLabels = {
  partial: '部分任务已完成', failed: '任务未完成', waiting_user: '等你确认后继续',
  clarify: '还需要你补充信息', budget_exhausted: '已到执行上限', budget: '执行时间已用完',
  no_progress: '没有新的进展，已停止重试', stuck: '已停止重复尝试',
  error: '执行遇到问题', cannot: '未能完成任务', fuse_tripped: '已到轮次上限',
  cancelled: '已停止生成',
}

export function turnProgress(steps = [], busy = false) {
  const rows = []
  const pending = new Map()
  const names = new Map()
  let round = 1, planned = 0, finished = 0, failed = 0, retries = 0, totalDone = 0
  let title = '正在理解你的问题', outcome = '', replying = false
  function add(text, kind = 'done') {
    if (text && rows.at(-1)?.text !== text) rows.push({ text, kind })
  }
  for (const { event, payload: p = {} } of steps) {
    const name = tools[p.tool] || (p.tool ? '调用 ' + String(p.tool).slice(0, 42) : '处理任务')
    const id = round + '/' + (p.task_id || p.tool)
    if (event === 'thinking') {
      switch (p.stage) {
        case 'planning':
          title = '我在梳理你的需求'
          add('开始分析问题')
          break
        case 'tools_running':
        case 'skill_dag_used':
          planned = p.count || 0
          title = '准备执行 ' + planned + ' 项操作'
          break
        case 'tool_retry':
          retries++
          title = name + '，正在第 ' + p.attempt + ' 次尝试'
          add(title, 'warn')
          break
        case 'synthesizing':
          title = outcome ? '我在整理已有结果和遇到的问题' : '我在整理回答'
          add('整理回答')
          break
        case 'deciding': outcome = '等你确认后继续'; break
        case 'retry': title = '准备重新执行上次的任务'; break
      }
    } else if (event === 'plan') {
      planned = p.tasks?.length || 0
      if (p.skill) add('已选用技能「' + p.skill + '」')
      if (planned) title = '已规划 ' + planned + ' 项操作'
    } else if (event === 'goal_round') {
      round = p.round || 1
      finished = 0
      if (round > 1) {
        planned = 0
        add('开始第 ' + round + ' 轮')
      }
    } else if (event === 'tool_call') {
      const count = (names.get(name) || 0) + 1
      names.set(name, count)
      const row = { text: count > 1 ? name + '（第 ' + count + ' 项）' : name, kind: 'active' }
      pending.set(id, row)
      rows.push(row)
      title = pending.size > 1 ? '正在并行处理 ' + pending.size + ' 项操作' : '正在' + name
    } else if (event === 'tool_result' || event === 'tool_error') {
      const ok = event === 'tool_result'
      const row = pending.get(id) || { text: name }
      if (!pending.has(id)) rows.push(row)
      pending.delete(id)
      row.kind = ok ? 'done' : 'warn'
      row.text += ok ? ' · 已完成' : ' · 未成功'
      finished++
      if (ok) totalDone++
      else failed++
      title = pending.size ? '正在' + pending.values().next().value.text : ok ? '已完成' + name : '这一步没成功，我在检查结果'
    } else if (event === 'goal_continue') {
      title = '我在根据已有结果调整下一步'
      add('调整方案，准备第 ' + p.next_round + ' 轮')
    } else if (event === 'goal_stop') {
      outcome = stopLabels[p.reason || p.stop_reason] || ''
      if (outcome) add(outcome, 'warn')
    } else if (event.startsWith('subagent_')) {
      const who = String(p.name || '子任务').slice(0, 32)
      const bad = ['failed', 'blocked', 'timeout', 'cancelled'].includes(p.status)
      const what = event === 'subagent_spawned' ? '开始处理'
        : event === 'subagent_done' ? (bad ? '未完成' : '已返回') : String(p.progress || '处理中').slice(0, 48)
      title = who + ' · ' + what
      add(title, bad ? 'warn' : 'done')
    } else if (event === 'clarification_request' || event === 'decision_request') {
      outcome = event === 'decision_request' ? '等你选择下一步' : '还需要你补充信息'
    } else if (event === 'reply_started') {
      replying = true
      title = '正在回复你'
    } else if (event === 'cancelled' || event === 'error') {
      outcome = event === 'cancelled' ? '已停止生成' : '本轮遇到问题'
    }
  }
  if (!busy) {
    for (const row of pending.values()) {
      row.kind = 'warn'
      row.text += ' · 未收到结果'
    }
    title = outcome || (totalDone ? '已完成 ' + totalDone + ' 项操作' : '已回复')
  }
  return { title, rows, round, planned, finished, totalDone, failed, retries, replying, outcome }
}
