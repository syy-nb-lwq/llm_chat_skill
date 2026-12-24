<template>
  <!--
    本轮进度卡片：把后端推过来的流转事件（thinking / plan / tool_* / goal_* …）
    翻成一句人话，贴在对话里。

    以前这些信息只进「流转」标签，用户发完一句就盯着空白聊天区——
    不知道 agent 是在想、在调工具，还是已经挂了。
  -->
  <div class="activity" :class="{ 'is-done': !busy }">
    <div v-if="!visibleRows.length" class="activity-row is-active">
      <span class="activity-dot"></span>
      <span class="activity-text">已发出，正在理解你的问题…</span>
    </div>
    <div v-if="hiddenCount" class="activity-more">
      前面还有 {{ hiddenCount }} 步（完整记录看左侧「流转」）
    </div>
    <div
      v-for="(row, i) in visibleRows"
      :key="i"
      class="activity-row"
      :class="[row.event, { 'is-active': isCurrentRow(i), 'is-error': isError(row) }]"
    >
      <span class="activity-dot"></span>
      <span class="activity-text">{{ row.text }}</span>
    </div>
  </div>
</template>

<script>
//: 最多显示多少行，再长的就折叠掉前面的（完整记录在「流转」标签里）
const MAX_ROWS = 10

const INTENT_LABELS = {
  chitchat: '闲聊',
  task: '任务',
  teach: '教学',
  retry: '重试',
  manager: '技能管理',
  clarify: '需要澄清',
}

//: 目标循环的停止原因（goal_runner.STOP_* 的封闭枚举）
const STOP_LABELS = {
  accepted: '目标已达成',
  partial: '部分达成',
  no_progress: '没进展，停止重试',
  stuck: '卡住了，停止重试',
  cannot: '做不到',
  budget_exhausted: '步数/时间预算用尽',
  budget: '步数/时间预算用尽',
  fuse_tripped: '触发熔断',
  cancelled: '已取消',
  blocked: '上游失败导致阻塞',
}

export default {
  name: 'ActivityTrace',
  props: {
    /** App.vue 收集的步骤流：[{ event, payload }] */
    steps: { type: Array, default: () => [] },
    /** 这一轮是否还在进行（进行中最后一行会闪动） */
    busy: Boolean,
  },
  computed: {
    /** 翻译成 [{ event, text }]，翻不出人话的（空文本）直接丢掉，不占一行 */
    rows() {
      return (this.steps || [])
        .map((step) => ({ event: step.event, text: this.describeStep(step) }))
        .filter((row) => row.text)
    },
    visibleRows() {
      const list = this.rows
      return list.length > MAX_ROWS ? list.slice(-MAX_ROWS) : list
    },
    hiddenCount() {
      return Math.max(0, this.rows.length - MAX_ROWS)
    },
  },
  methods: {
    isCurrentRow(i) {
      return this.busy && i === this.visibleRows.length - 1
    },
    isError(step) {
      return step.event === 'tool_error' || step.event === 'error'
    },
    clip(text, n = 60) {
      const s = String(text || '').replace(/\s+/g, ' ').trim()
      return s.length > n ? s.slice(0, n) + '…' : s
    },
    /** 把一条步骤翻译成用户看得懂的一句话 */
    describeStep(step) {
      const p = (step && step.payload) || {}
      switch (step.event) {
        case 'thinking':
          return this.describeThinking(p)
        case 'plan': {
          const tasks = Array.isArray(p.tasks) ? p.tasks : []
          const names = tasks
            .map((t) => (t && (t.type || t.tool)) || '')
            .filter(Boolean)
          const intent = INTENT_LABELS[p.intent] || p.intent || '—'
          const skill = p.skill ? `技能「${p.skill}」` : '不用技能'
          const body = names.length ? `（${names.join('、')}）` : ''
          return `规划完成：${intent} · ${skill} · ${tasks.length} 个工具任务${body}`
        }
        case 'tool_call':
          return `调用工具 ${p.tool || '?'}${this.paramsBrief(p.params)}`
        case 'tool_result':
          return `${p.tool || '工具'} 已返回`
        case 'tool_error':
          return `${p.tool || '工具'} 执行失败：${this.clip(p.error || '未知错误', 80)}`
        case 'goal_round':
          return `第 ${p.round || '?'}/${p.max_rounds || '?'} 轮${p.plan_detail ? '：' + this.clip(p.plan_detail) : ''}`
        case 'goal_continue':
          return `还没做完，继续第 ${p.next_round || '?'} 轮${p.remaining ? '：' + this.clip(p.remaining) : ''}`
        case 'goal_stop': {
          // 正常收尾（accepted）不占一行：「工具阶段结束（…目标已达成）」那条已经说了；
          // 只有提前停（预算用尽 / 卡住 / 做不到）才值得单独告诉用户。
          if (!p.reason || p.reason === 'accepted') return ''
          const label = STOP_LABELS[p.reason] || p.reason
          return `目标循环提前结束：${label}${p.detail ? '（' + this.clip(p.detail) + '）' : ''}`
        }
        case 'goal_prep_only': {
          const tools = Array.isArray(p.tools) ? p.tools.filter(Boolean) : []
          return `只把工具准备好了${tools.length ? '（' + tools.join('、') + '）' : ''}，还没真正用上`
        }
        case 'subagent_spawned':
          return `派出子智能体：${this.subagentName(p)}`
        case 'subagent_progress':
          return `子智能体 ${this.subagentName(p)}：${p.progress || p.status || '进行中'}`
        case 'subagent_done':
          return `子智能体 ${this.subagentName(p)} ${this.subagentStatus(p.status)}`
        case 'feedback_ack':
          return p.ok ? '反馈已记录' : '反馈没记录上'
        case 'decision_resolved':
          return `已按你的选择继续：${this.clip(p.choice_label || '', 60)}`
        case 'teaching_interactive':
          return '正在生成想确认的问题…'
        case 'error':
          return `出错：${this.clip(p.message || '', 80)}`
        default:
          return step.event || ''
      }
    },
    describeThinking(p) {
      switch (p.stage) {
        case 'planning':
          return '正在理解你的问题，规划要做哪些步骤'
        case 'tools_running':
          return `开始执行 ${p.count || 0} 个工具任务`
        case 'synthesizing':
          return '正在组织回答'
        case 'chitchat':
          return '简单对话，直接回答'
        case 'teaching_detect':
          return '在判断这条是不是在教我新做法'
        case 'retry':
          return '你要我重试上一轮'
        case 'no_retry_history':
          return '没有可以重试的历史'
        case 'manage_intent':
          return '处理技能管理类请求'
        case 'clarifying':
          return `需要先跟你确认需求（第 ${p.round || 1} 轮）`
        case 'skill_dag_used':
          return `按技能「${p.skill}」的 ${p.count || 0} 步来执行`
        case 'dag_skip':
          return `跳过技能步骤：${this.clip(p.issue || '')}`
        case 'goal_loop_done':
          return `工具阶段结束（${p.rounds || 1} 轮，${p.completed ? '目标已达成' : '目标未达成'}）`
        case 'goal_incomplete':
          return '目标没完全达成，回答里会如实说明'
        default:
          return `处理中${p.stage ? '：' + p.stage : ''}`
      }
    },
    /** 工具参数太长了像一堵墙，只留前一小段 */
    paramsBrief(params) {
      if (!params || typeof params !== 'object' || !Object.keys(params).length) return ''
      let text = ''
      try { text = JSON.stringify(params) } catch { return '' }
      return `（${this.clip(text, 60)}）`
    },
    subagentName(p) {
      return p.name || this.clip(p.goal || '', 30) || p.id || '子任务'
    },
    subagentStatus(status) {
      const map = {
        done: '完成',
        completed: '完成',
        failed: '失败',
        timeout: '超时',
        blocked: '受阻',
        running: '进行中',
      }
      return map[status] || status || '结束'
    },
  },
}
</script>

<style scoped>
.activity {
  width: 100%;
  max-width: 860px;
  margin: 0 auto 18px;
  padding: 10px 14px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 14px;
  border-top-left-radius: 4px;
  display: flex;
  flex-direction: column;
  gap: 7px;
  font-size: 12.5px;
}
.activity-row {
  display: flex;
  gap: 9px;
  align-items: flex-start;
  line-height: 1.5;
  color: var(--text-2);
}
.activity-dot {
  flex-shrink: 0;
  width: 7px;
  height: 7px;
  margin-top: 6px;
  border-radius: 50%;
  background: var(--border-strong);
}
.activity-row.is-active {
  color: var(--text);
  font-weight: 500;
}
.activity-row.is-active .activity-dot {
  background: var(--primary);
  animation: activity-pulse 1s ease-in-out infinite;
}
.activity-row.tool_result .activity-dot {
  background: var(--success);
}
.activity-row.is-error .activity-dot {
  background: var(--danger);
}
.activity-row.is-error .activity-text {
  color: var(--danger);
}
.activity-text {
  flex: 1;
  word-break: break-word;
}
.activity-more {
  font-size: 11.5px;
  color: var(--text-3);
}
.activity.is-done {
  opacity: 0.85;
}
@keyframes activity-pulse {
  0%,
  100% {
    opacity: 0.3;
    transform: scale(0.8);
  }
  50% {
    opacity: 1;
    transform: scale(1.15);
  }
}
</style>
