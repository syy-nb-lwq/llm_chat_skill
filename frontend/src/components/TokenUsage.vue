<template>
  <details class="usage">
    <summary>
      <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
        <ellipse cx="8" cy="4" rx="5.5" ry="2.4" />
        <path d="M2.5 4v4c0 3.2 11 3.2 11 0V4M2.5 8v4c0 3.2 11 3.2 11 0V8" />
      </svg>
      <strong v-if="unavailable">本轮用量暂不可用</strong>
      <template v-else>
        <strong>{{ label }} {{ format(usage.total_tokens) }} tokens</strong>
        <span>输入 {{ format(usage.input_tokens) }}</span>
        <span>输出 {{ format(usage.output_tokens) }}</span>
      </template>
      <span class="info" aria-hidden="true">ⓘ</span>
    </summary>
    <p v-if="usage.source === 'none'">这轮没有调用模型。</p>
    <p v-else>
      本轮共发起 {{ usage.calls }} 次模型请求，包含规划、子任务和回答，后台评价与学习另计。
      <template v-if="usage.incomplete_calls">{{ usage.incomplete_calls }} 次请求未完整返回，统计可能不全。</template>
      <template v-if="usage.estimated_calls">{{ usage.estimated_calls }} 次缺少精确统计，按文本估算，不含图片用量。</template>
    </p>
  </details>
</template>

<script>
export default {
  name: 'TokenUsage',
  props: { usage: { type: Object, required: true } },
  computed: {
    unavailable() { return this.usage.source === 'partial' && !this.usage.total_tokens },
    label() {
      if (this.usage.source === 'partial') return this.usage.estimated_calls ? '部分估算' : '已统计'
      return this.usage.estimated_calls ? '本轮约' : '本轮'
    },
  },
  methods: {
    format(value) { return Number.isFinite(value) ? value.toLocaleString('zh-CN') : '—' },
  },
}
</script>

<style scoped>
.usage { font-size: 12px; max-width: 100%; line-height: 1.6; font-variant-numeric: tabular-nums; color: var(--text-2); }
summary { display: flex; flex-wrap: wrap; align-items: center; gap: 3px 10px; list-style: none; padding: 3px 0; cursor: pointer; }
summary::-webkit-details-marker { display: none; }
summary:hover, .usage[open] strong { color: var(--primary); }
strong { font-weight: 550; }
.info { font-size: 13px; }
p { max-width: 38em; margin: 2px 0 0; padding: 8px 12px; border-radius: 8px; background: var(--surface-2); }
</style>
