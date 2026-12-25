<template>
  <section class="activity" :class="{ live: busy, attention: !busy && view.outcome }">
    <button type="button" class="summary" :aria-expanded="expanded" :disabled="!view.rows.length"
            @click="expanded = !expanded">
      <span class="mark" aria-hidden="true">
        <span v-if="busy" class="spinner"></span>
        <svg v-else viewBox="0 0 20 20" width="17" height="17" fill="none" stroke="currentColor"
             stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="10" cy="10" r="8" />
          <path :d="view.outcome ? 'M10 6v4m0 3v.1' : 'M6 10l3 3 5-6'" />
        </svg>
      </span>
      <span class="headline" role="status" aria-live="polite">{{ view.title }}</span>
      <span v-if="view.round > 1" class="metric">第 {{ view.round }} 轮</span>
      <span class="metric elapsed">{{ seconds ? seconds + ' 秒' : '不足 1 秒' }}</span>
      <svg v-if="view.rows.length" class="chevron" viewBox="0 0 16 16" width="15" height="15"
           :class="{ open: expanded }" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
        <path d="M3 6l5 5 5-5" />
      </svg>
    </button>
    <div v-if="busy && view.planned && !view.replying" class="progress">
      <progress :max="view.planned" :value="Math.min(view.finished, view.planned)" aria-label="当前轮次已返回的工具任务"></progress>
      <span>{{ view.finished }} / {{ view.planned }} 项已返回</span>
    </div>
    <div v-if="busy && seconds >= 10 && !view.replying" class="hint">
      {{ view.finished ? '已经收到部分结果，我会继续汇总。' : '这一步需要一点时间，有新进展会显示在这里。' }}
    </div>
    <ol v-if="expanded || (busy && !view.replying && view.rows.length > 1)" class="timeline">
      <li v-for="(row, i) in (expanded ? view.rows : view.rows.slice(-3))" :key="i" :class="row.kind">
        <span class="dot" aria-hidden="true"></span>{{ row.text }}
      </li>
    </ol>
  </section>
</template>

<script>
import { turnProgress } from '../turnProgress.js'

export default {
  name: 'ActivityTrace',
  props: {
    steps: { type: Array, default: () => [] },
    summary: Object,
    busy: Boolean,
    startedAt: Number,
    duration: Number,
  },
  data() { return { expanded: false, now: Date.now(), timer: null } },
  computed: {
    view() { return this.summary || turnProgress(this.steps, this.busy) },
    seconds() {
      const ms = this.busy ? this.now - (this.startedAt || this.now) : this.duration
      return Math.max(0, Math.floor((ms || 0) / 1000))
    },
  },
  watch: {
    busy: {
      immediate: true,
      handler(active) {
        clearInterval(this.timer)
        if (active) this.timer = setInterval(() => { this.now = Date.now() }, 1000)
        else this.expanded = false
      },
    },
  },
  beforeUnmount() { clearInterval(this.timer) },
}
</script>

<style scoped>
.activity { width: 100%; max-width: 860px; margin: 0 auto 8px; font-size: 12px; color: var(--text-2); }
.activity.live { margin-bottom: 14px; padding: 12px 14px; background: var(--surface); border: 1px solid var(--primary-border); border-radius: 12px; }
.summary { display: flex; align-items: center; gap: 8px; width: fit-content; max-width: 100%; background: none; border: 0; padding: 3px 0; text-align: left; cursor: pointer; font: inherit; color: inherit; }
.summary:disabled { cursor: default; opacity: 1; }
.summary:not(:disabled):hover .headline, .live .headline { color: var(--primary); }
.headline { font-weight: 550; overflow-wrap: anywhere; }
.live .headline { font-size: 14px; }
.mark { display: grid; place-items: center; color: var(--success); }
.attention .mark, .warn { color: var(--warn); }
.spinner { width: 15px; height: 15px; border-radius: 50%; border: 2px solid var(--primary-border); border-top-color: var(--primary); animation: spin .85s linear infinite; }
.metric { font-variant-numeric: tabular-nums; white-space: nowrap; }
.elapsed { padding-left: 9px; border-left: 1px solid var(--border); }
.chevron { transition: transform .18s; flex-shrink: 0; }
.open { transform: rotate(180deg); }
.progress { display: flex; align-items: center; gap: 10px; margin: 9px 0 0 23px; font-variant-numeric: tabular-nums; }
progress { flex: 1; max-width: 200px; height: 5px; border: none; accent-color: var(--primary); border-radius: 6px; overflow: hidden; }
progress::-webkit-progress-bar { background: var(--surface-3); }
progress::-webkit-progress-value { background: var(--primary); transition: width .25s; }
.hint { margin: 9px 0 0 23px; line-height: 1.6; }
.timeline { margin: 7px 0 0 7px; list-style: none; padding: 0 0 0 15px; border-left: 1px solid var(--border); }
li { position: relative; line-height: 1.6; padding: 3px 0; overflow-wrap: anywhere; }
.dot { position: absolute; top: 10px; left: -19px; width: 7px; height: 7px; border-radius: 50%; background: var(--border-strong); box-shadow: 0 0 0 3px var(--surface); }
.active .dot { background: var(--primary); }
.warn .dot { background: var(--warn); }
@keyframes spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spinner { animation: none; } .chevron, progress { transition: none; } }
</style>
