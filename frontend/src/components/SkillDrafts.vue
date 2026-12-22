<template>
  <div class="skill-drafts">
    <div class="header-row">
      <h4>待批准 <span v-if="drafts.length" class="count">{{ drafts.length }}</span></h4>
      <div class="head-actions">
        <button
          v-if="riskyCount"
          class="purge"
          :disabled="loading || purging"
          @click="purgeRisky"
        >清理建议改写的 {{ riskyCount }}</button>
        <button class="reload" @click="load" :disabled="loading">↻ 刷新</button>
      </div>
    </div>

    <p class="hint">
      skill 是做事的方法，不是做过的事。同一类事要攒够 <b>3 次</b> 观察、<b>且真说出学到的东西</b>才够格晋升 ——
      光重复 100 次也成不了技能。已有技能再有新判断时产出修订（版本 +1），不是又添一条。
      每条草稿都标了「价值」判定，批准前可点开看它凭什么。
    </p>

    <div v-if="loading" class="empty">加载中...</div>
    <div v-else-if="drafts.length === 0" class="empty">暂无待批准草稿</div>

    <div v-for="d in drafts" :key="d.id" class="draft-card" :class="{ risky: hasIssues(d) }">
      <div class="draft-head" @click="toggle(d.id)">
        <span class="name">{{ d.name || '(未命名)' }}</span>
        <span v-if="d.revision_of" class="badge rev">修订 v{{ d.base_version || '?' }}</span>
        <span
          v-if="valueOf(d).valuable === false"
          class="badge bad"
          title="这条没有可迁移的判断，批准前请仔细看"
        >无价值</span>
        <span
          v-else-if="valueOf(d).valuable === true"
          class="badge value"
          title="命中了可迁移的判断信号"
        >有价值</span>
        <span v-if="hasIssues(d)" class="badge bad">建议改写</span>
        <span v-else-if="warnCount(d)" class="badge warn">{{ warnCount(d) }} 处提醒</span>
        <span v-else class="badge ok">可批准</span>
        <span class="caret">{{ expanded[d.id] ? '▼' : '▶' }}</span>
      </div>

      <p v-if="d.capability" class="capability">{{ d.capability }}</p>
      <div class="origin" v-if="d.origin">来自：{{ d.origin }}</div>

      <div v-if="expanded[d.id]" class="detail">
        <div class="section-title">方法论</div>
        <pre class="method">{{ d.method }}</pre>

        <div v-if="valueOf(d).reason" class="value-note" :class="valueOf(d).valuable ? 'good' : 'poor'">
          {{ valueOf(d).valuable ? '✓ 价值：' : '⛔ 价值存疑：' }}{{ valueOf(d).reason }}
        </div>

        <template v-if="qualityOf(d).issues && qualityOf(d).issues.length">
          <div class="note bad-note">⛔ {{ qualityOf(d).issues.join('；') }}</div>
        </template>
        <div v-for="w in (qualityOf(d).warnings || [])" :key="w" class="note warn-note">⚠ {{ w }}</div>

        <div v-if="(d.patterns || []).length" class="section-title">触发词</div>
        <div class="patterns">
          <span v-for="p in d.patterns" :key="p" class="pattern">{{ p }}</span>
        </div>

        <div v-if="(d.steps || []).length" class="section-title">步骤（自动记录）</div>
        <div class="steps">
          <span v-for="s in d.steps" :key="s.tool + s.name" class="step">🔧 {{ s.tool }}</span>
        </div>

        <div class="actions">
          <button class="approve" :disabled="busy === d.id" @click="approve(d)">
            {{ hasIssues(d) ? '仍要批准' : '批准启用' }}
          </button>
          <button class="discard" :disabled="busy === d.id" @click="discard(d)">丢弃</button>
        </div>
      </div>
    </div>

    <div class="comp-section">
      <div class="header-row comp-header" @click="showComps = !showComps">
        <h4>能力档案 <span class="count">{{ competences.length }}</span></h4>
        <span class="caret">{{ showComps ? '▼' : '▶' }}</span>
      </div>
      <p class="hint">
        同一类事做过几次、还差几次够格 —— 技能就是从这些观察里长出来的。
      </p>
      <div v-show="showComps">
        <div v-if="!competences.length" class="empty">还没观察到可归类的能力</div>
        <div v-for="c in competences" :key="c.key" class="comp-card">
          <div class="comp-head">
            <span class="name">{{ c.title }}</span>
            <span
              class="badge"
              :class="c.has_skill ? 'ok' : (c.ready ? 'warn' : 'mut')"
            >{{ c.has_skill ? ('已成技能 v' + c.version) : (c.ready ? '够格' : c.progress) }}</span>
          </div>
          <div class="comp-meta">{{ c.reason }}<span v-if="c.revisions"> · 已修订 {{ c.revisions }} 次</span></div>
          <div v-if="(c.insights || []).length" class="comp-insights">
            <div v-for="(ins, i) in c.insights" :key="i" class="insight">💡 {{ ins }}</div>
          </div>
          <div class="comp-foot">
            <span class="key">{{ c.key }}</span>
            <button class="forget" @click="forget(c)">忘掉</button>
          </div>
        </div>
      </div>
    </div>

    <div v-if="toast" class="toast">{{ toast }}</div>
  </div>
</template>

<script>
import { skillDraftsApi, competenceApi } from '../api/client'

export default {
  name: 'SkillDrafts',
  emits: ['approved'],
  data() {
    return {
      drafts: [],
      competences: [],
      loading: false,
      busy: '',
      purging: false,
      expanded: {},
      showComps: false,
      toast: '',
    }
  },
  computed: {
    riskyCount() {
      return this.drafts.filter((d) => this.hasIssues(d)).length
    },
  },
  mounted() {
    this.load()
  },
  methods: {
    qualityOf(d) {
      return d.quality || {}
    },
    valueOf(d) {
      return d.value || {}
    },
    hasIssues(d) {
      const q = this.qualityOf(d)
      return !!(q.issues && q.issues.length)
    },
    warnCount(d) {
      const q = this.qualityOf(d)
      return (q.warnings || []).length
    },
    toggle(id) {
      this.expanded[id] = !this.expanded[id]
    },
    async loadCompetences() {
      try {
        const data = await competenceApi.list()
        this.competences = data.items || []
      } catch (e) {
        // 档案只是解释性信息，读不到不该挡住草稿审批
        this.competences = []
      }
    },
    async forget(c) {
      if (!confirm(`忘掉「${c.title}」这条档案？\n\n以后同类任务会重新从 0 开始计数。`)) return
      try {
        await competenceApi.forget(c.key)
        this.flash(`已忘掉「${c.title}」`)
        await this.loadCompetences()
      } catch (e) {
        this.flash('忘掉失败: ' + e.message)
      }
    },
    async load() {
      this.loading = true
      try {
        const data = await skillDraftsApi.list()
        this.drafts = data.drafts || []
      } catch (e) {
        this.flash('读取草稿失败: ' + e.message)
      } finally {
        this.loading = false
      }
      this.loadCompetences()
    },
    async approve(d) {
      const warn = this.hasIssues(d)
        ? `这条正文点名了工具，更像执行日志而不是方法论。\n批准后它会参与技能匹配，确定继续？`
        : `批准「${d.name}」并启用？`
      if (!confirm(warn)) return
      this.busy = d.id
      try {
        await skillDraftsApi.approve(d.id)
        this.flash(`已启用「${d.name}」`)
        this.$emit('approved')
        await this.load()
      } catch (e) {
        this.flash('批准失败: ' + e.message)
      } finally {
        this.busy = ''
      }
    },
    async discard(d) {
      if (!confirm(`丢弃「${d.name}」？该方法论不会再被沉淀。`)) return
      this.busy = d.id
      try {
        await skillDraftsApi.discard(d.id)
        this.flash('已丢弃')
        await this.load()
      } catch (e) {
        this.flash('丢弃失败: ' + e.message)
      } finally {
        this.busy = ''
      }
    },
    async purgeRisky() {
      const targets = this.drafts.filter((d) => this.hasIssues(d))
      if (!targets.length) return
      if (!confirm(
        `丢弃这 ${targets.length} 条「正文在点名工具」的草稿？\n\n` +
        `它们的正文是执行顺序的复述，批准进库只会污染技能匹配。`
      )) return
      this.purging = true
      let ok = 0
      for (const d of targets) {
        try {
          await skillDraftsApi.discard(d.id)
          ok += 1
        } catch (e) {
          this.flash(`丢弃「${d.name}」失败: ${e.message}`)
        }
      }
      this.purging = false
      this.flash(`已丢弃 ${ok} 条`)
      await this.load()
    },
    flash(msg) {
      this.toast = msg
      clearTimeout(this._timer)
      this._timer = setTimeout(() => { this.toast = '' }, 2600)
    },
  },
}
</script>

<style scoped>
.skill-drafts {
  padding: 2px 0;
}
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}
.header-row h4 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
  display: flex;
  align-items: center;
  gap: 6px;
}
.count {
  font-size: 10px;
  padding: 2px 7px;
  border-radius: 999px;
  background: var(--warn-soft);
  color: var(--warn);
  font-weight: 500;
}
.head-actions {
  display: flex;
  gap: 6px;
  align-items: center;
}
.purge {
  background: var(--danger-soft);
  border: 1px solid #fecaca;
  color: var(--danger);
  padding: 5px 10px;
  border-radius: 8px;
  cursor: pointer;
  font-size: 11px;
}
.purge:hover:not(:disabled) {
  background: #fecaca;
}
.purge:disabled {
  opacity: 0.5;
  cursor: default;
}
.reload {
  background: var(--surface);
  border: 1px solid var(--border);
  color: var(--text-2);
  padding: 5px 10px;
  border-radius: 8px;
  cursor: pointer;
  font-size: 12px;
  transition: background 0.15s;
}
.reload:hover:not(:disabled) {
  background: var(--surface-2);
}
.reload:disabled {
  opacity: 0.5;
}
.hint {
  margin: 0 0 12px;
  font-size: 11px;
  line-height: 1.65;
  color: var(--text-3);
}
.hint b {
  color: var(--text-2);
}
.empty {
  color: var(--text-3);
  padding: 16px;
  text-align: center;
  font-size: 12.5px;
}
.draft-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-left: 3px solid var(--warn);
  border-radius: var(--radius);
  padding: 11px 12px;
  margin-bottom: 8px;
}
.draft-card.risky {
  border-left-color: var(--danger);
}
.draft-head {
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  user-select: none;
}
.name {
  font-weight: 600;
  font-size: 13px;
  color: var(--text);
}
.badge {
  font-size: 10px;
  padding: 2px 7px;
  border-radius: 999px;
  white-space: nowrap;
}
.badge.ok { background: var(--success-soft); color: var(--success); }
.badge.warn { background: var(--warn-soft); color: var(--warn); }
.badge.bad { background: var(--danger-soft); color: var(--danger); }
.badge.value { background: var(--purple-soft); color: var(--purple); }
.badge.rev { background: var(--info-soft); color: var(--info); }
.badge.mut { background: var(--surface-3); color: var(--text-2); }
.caret {
  margin-left: auto;
  color: var(--text-3);
  font-size: 10px;
}
.capability {
  margin: 8px 0 4px;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-2);
}
.origin {
  font-size: 11px;
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.detail {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
}
.section-title {
  font-size: 10.5px;
  font-weight: 600;
  color: var(--text-3);
  letter-spacing: 0.4px;
  margin: 10px 0 5px;
}
.method {
  margin: 0;
  padding: 9px 10px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 11.5px;
  line-height: 1.65;
  color: var(--text-2);
  white-space: pre-wrap;
  font-family: var(--font);
}
.note {
  margin-top: 6px;
  padding: 6px 9px;
  border-radius: 8px;
  font-size: 11px;
  line-height: 1.55;
}
.bad-note { background: var(--danger-soft); color: var(--danger); }
.warn-note { background: var(--warn-soft); color: var(--warn); }
.value-note {
  margin-top: 6px;
  padding: 6px 9px;
  border-radius: 8px;
  font-size: 11px;
  line-height: 1.55;
}
.value-note.good { background: var(--purple-soft); color: var(--purple); }
.value-note.poor { background: var(--danger-soft); color: var(--danger); }
.patterns {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.pattern {
  font-size: 10.5px;
  padding: 2px 7px;
  background: var(--purple-soft);
  color: var(--purple);
  border-radius: 999px;
}
.steps {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.step {
  font-size: 10.5px;
  padding: 2px 7px;
  background: var(--info-soft);
  color: var(--info);
  border-radius: 999px;
}
.actions {
  display: flex;
  gap: 8px;
  margin-top: 12px;
}
.approve {
  background: var(--success-soft);
  color: var(--success);
  border: 1px solid #bbf7d0;
  padding: 6px 13px;
  border-radius: 8px;
  cursor: pointer;
  font-size: 12px;
  font-weight: 500;
}
.approve:hover:not(:disabled) {
  background: #bbf7d0;
}
.discard {
  background: transparent;
  color: var(--danger);
  border: 1px solid #fecaca;
  padding: 6px 13px;
  border-radius: 8px;
  cursor: pointer;
  font-size: 12px;
}
.discard:hover:not(:disabled) {
  background: var(--danger-soft);
}
.actions button:disabled {
  opacity: 0.5;
  cursor: default;
}
.comp-section {
  margin-top: 16px;
  padding-top: 12px;
  border-top: 1px solid var(--border);
}
.comp-header {
  cursor: pointer;
  user-select: none;
}
.comp-card {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-left: 3px solid var(--border-strong);
  border-radius: var(--radius);
  padding: 9px 11px;
  margin-bottom: 6px;
}
.comp-head {
  display: flex;
  align-items: center;
  gap: 8px;
}
.comp-meta {
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-2);
  line-height: 1.5;
}
.comp-insights {
  margin-top: 5px;
}
.insight {
  font-size: 11px;
  color: var(--purple);
  line-height: 1.5;
  padding: 2px 0;
}
.comp-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 5px;
}
.comp-foot .key {
  font-size: 10px;
  color: var(--text-3);
  font-family: var(--mono);
}
.forget {
  background: transparent;
  border: 1px solid var(--border);
  color: var(--text-2);
  padding: 2px 8px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 10.5px;
}
.forget:hover {
  color: var(--danger);
  border-color: #fecaca;
  background: var(--danger-soft);
}
.toast {
  position: fixed;
  bottom: 28px;
  left: 50%;
  transform: translateX(-50%);
  background: var(--text);
  color: #fff;
  padding: 9px 18px;
  border-radius: 999px;
  font-size: 12px;
  box-shadow: var(--shadow);
  z-index: 100;
}
</style>
