<template>
  <div class="flow-panel">
    <div v-if="turns.length === 0" class="empty">等待输入...</div>
    <div v-for="turn in turns" :key="turn.trace_id" class="turn">
      <div class="turn-header">
        <span class="turn-no">#{{ turn.index }}</span>
        <span class="trace-id" :title="turn.trace_id">
          🔗 {{ turn.trace_id ? turn.trace_id.slice(0, 12) : 'local' }}
        </span>
        <span v-if="turn.duration_ms" class="duration">⏱ {{ turn.duration_ms }}ms</span>
        <span class="step-count">{{ turn.steps.length }} 步</span>
      </div>
      <div class="turn-steps">
        <div
          v-for="(step, idx) in turn.steps"
          :key="idx"
          class="step"
          :class="[step.event, step.status, { expanded: isExpanded(turn.trace_id, idx) }]"
          @click="toggle(turn.trace_id, idx, step)"
        >
          <span class="step-icon">{{ iconFor(step.event) }}</span>
          <span class="step-event">{{ step.event }}</span>
          <span class="step-text">{{ summaryOf(step) }}</span>
          <span v-if="hasDetail(step)" class="expand">{{ isExpanded(turn.trace_id, idx) ? '▼' : '▶' }}</span>
        </div>
        <div v-if="expandedPayload" class="step-detail">
          <div class="detail-header">
            <span class="detail-title">{{ expandedPayload.event }}</span>
            <button class="copy-btn" @click="copy(expandedPayload.payload)">📋 复制</button>
            <button class="close-btn" @click="expandedPayload = null">✕</button>
          </div>
          <pre>{{ formatJson(expandedPayload.payload) }}</pre>
        </div>
      </div>
    </div>
  </div>
</template>

<script>
export default {
  name: 'FlowPanel',
  props: {
    turns: { type: Array, default: () => [] },
  },
  data() {
    return { expandedPayload: null }
  },
  methods: {
    iconFor(event) {
      const icons = {
        thinking: '🔄',
        plan: '📋',
        tool_call: '🔧',
        tool_result: '✓',
        tool_error: '✗',
        message_delta: '💬',
        message_final: '📝',
        error: '❌',
        skill_learned: '✨',
        clarification_request: '❓',
        decision_request: '⚖️',
        decision_resolved: '✅',
      }
      return icons[event] || '•'
    },
    summaryOf(step) {
      const event = step.event
      const p = step.payload || {}
      switch (event) {
        case 'thinking':
          return `阶段: ${p.stage || ''}`
        case 'plan':
          return `意图: ${p.intent || ''} | 技能: ${p.skill || '无'} | ${(p.tasks||[]).length} 个任务`
        case 'tool_call': {
          const params = JSON.stringify(p.params || {})
          const short = params.length > 40 ? params.slice(0, 40) + '…' : params
          return `[${p.task_id || '-'}] ${p.tool} ${short}`
        }
        case 'tool_result':
          return `[${p.task_id || '-'}] ${p.tool} ✓`
        case 'tool_error':
          return `[${p.task_id || '-'}] ${p.tool} 失败: ${p.error || ''}`
        case 'message_delta':
          return `+${(p.delta || '').length} 字符`
        case 'message_final':
          return `完成 ${(p.content || '').length} 字符`
        case 'error':
          return p.message || ''
        case 'skill_learned':
          return `${p.name} v${p.version} | 步骤 ${p.step_count} | ${(p.patterns||[]).join(', ')}`
        case 'clarification_request':
          return `澄清: ${p.question || ''}${(p.options||[]).length ? ' | 选项: ' + p.options.join(', ') : ''}`
        case 'decision_request':
          return `决策[${p.risk === 'major' ? '重大' : '普通'}]: ${p.question || ''} | ${(p.options || []).map((o) => o.label).join(' / ')}`
        case 'decision_resolved':
          return `已拍板: ${p.choice_label || ''}`
        default:
          return ''
      }
    },
    hasDetail(step) {
      if (!step) return false
      // 这些事件内容太碎,不展开
      const noDetail = new Set(['thinking', 'message_delta'])
      return !noDetail.has(step.event)
    },
    expandedKey(traceId, idx) { return `${traceId}#${idx}` },
    isExpanded(traceId, idx) {
      return this.expandedPayload && this.expandedPayload._key === this.expandedKey(traceId, idx)
    },
    toggle(traceId, idx, step) {
      if (!this.hasDetail(step)) return
      const key = this.expandedKey(traceId, idx)
      if (this.expandedPayload && this.expandedPayload._key === key) {
        this.expandedPayload = null
        return
      }
      this.expandedPayload = {
        _key: key,
        event: step.event,
        payload: step.payload || {},
      }
    },
    formatJson(obj) {
      try { return JSON.stringify(obj, null, 2) } catch { return String(obj) }
    },
    async copy(text) {
      try {
        await navigator.clipboard.writeText(this.formatJson(text))
      } catch {}
    },
  },
}
</script>

<style scoped>
.flow-panel {
  padding: 2px 0;
  font-size: 13px;
}
.empty {
  color: var(--text-3);
  padding: 18px;
  text-align: center;
  font-size: 12.5px;
}
.turn {
  border-left: 2px solid var(--primary-border);
  padding-left: 12px;
  margin-bottom: 16px;
}
.turn-header {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 6px;
  font-size: 11px;
  color: var(--text-3);
}
.turn-no {
  font-weight: 600;
  color: var(--primary);
}
.trace-id {
  font-family: var(--mono);
}
.duration {
  color: var(--purple);
}
.step-count {
  margin-left: auto;
  font-size: 10.5px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  padding: 1px 7px;
  border-radius: 999px;
  color: var(--text-2);
}
.step {
  display: flex;
  gap: 6px;
  align-items: center;
  padding: 5px 8px;
  border-radius: 7px;
  cursor: pointer;
  transition: background 0.15s;
}
.step:hover {
  background: var(--surface-2);
}
.step.expanded {
  background: var(--primary-soft);
}
.step.tool_result,
.step.message_final {
  color: var(--success);
}
.step.tool_error,
.step.error {
  color: var(--danger);
}
.step.skill_learned {
  color: var(--warn);
}
.step-icon {
  width: 18px;
  flex-shrink: 0;
}
.step-event {
  font-weight: 500;
  min-width: 110px;
  color: var(--text-2);
  flex-shrink: 0;
  font-size: 12px;
}
.step-text {
  color: var(--text);
  flex: 1;
  word-break: break-all;
  font-size: 12px;
}
.expand {
  color: var(--text-3);
  font-size: 10px;
}
.step-detail {
  margin: 2px 0 8px 24px;
  padding: 10px 12px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  font-family: var(--mono);
  font-size: 11px;
  max-height: 320px;
  overflow: auto;
}
.detail-header {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 6px;
  padding-bottom: 5px;
  border-bottom: 1px solid var(--border);
}
.detail-title {
  font-weight: 600;
  color: var(--primary);
  font-family: inherit;
}
.copy-btn,
.close-btn {
  background: var(--surface);
  border: 1px solid var(--border);
  color: var(--text-2);
  padding: 2px 8px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 10.5px;
  font-family: var(--font);
}
.copy-btn:hover,
.close-btn:hover {
  background: var(--surface-3);
  color: var(--text);
}
.close-btn {
  margin-left: auto;
}
.step-detail pre {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-all;
  color: var(--text-2);
}
</style>
