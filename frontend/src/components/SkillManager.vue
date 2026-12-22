<template>
  <div class="skill-manager">
    <div class="header-row">
      <h4>技能库</h4>
      <div class="actions">
        <button class="reload" @click="reload" :disabled="loading">↻ 刷新</button>
      </div>
    </div>
    <div v-if="loading" class="empty">加载中...</div>
    <div v-else-if="grouped.length === 0" class="empty">暂无技能</div>
    <div v-for="grp in grouped" :key="grp.name" class="skill-group">
      <div class="skill-card" :class="{ expanded: expanded[grp.name] }">
        <div class="skill-card-header" @click="toggleCard(grp.name)">
          <span class="skill-name">{{ grp.name }}</span>
          <span class="version-badge">{{ grp.versions.length }} 版本</span>
          <span class="skill-source" :class="grp.latest.source">{{ grp.latest.source }}</span>
          <span
            v-if="qualityOf(grp.name)"
            class="quality-badge"
            :class="{ demoted: qualityOf(grp.name).demoted }"
            :title="qualityTitle(grp.name)"
          >{{ qualityText(grp.name) }}</span>
          <span class="caret">{{ expanded[grp.name] ? '▼' : '▶' }}</span>
        </div>
        <p v-if="grp.latest.capability" class="capability">{{ grp.latest.capability }}</p>
        <div v-if="(grp.latest.patterns || []).length" class="patterns">
          <span v-for="p in grp.latest.patterns" :key="p" class="pattern">{{ p }}</span>
        </div>
        <div v-if="expanded[grp.name]" class="detail">
          <!-- 版本切换 -->
          <div class="version-list">
            <div class="section-title">版本</div>
            <div
              v-for="v in grp.versions"
              :key="v.version"
              class="version-row"
              :class="{ active: v.version === grp.latest.version }"
            >
              <span class="version-no">v{{ v.version }}</span>
              <span v-if="v.version === grp.latest.version" class="latest-tag">最新</span>
              <span class="version-time">{{ formatTime(v.updated_at || v.created_at) }}</span>
              <span class="version-source" :class="v.source">{{ v.source }}</span>
              <button class="del-btn" @click.stop="confirmDelete(grp.name, v.version, $event)" title="删除该版本">✕</button>
            </div>
            <button class="del-all" @click.stop="confirmDelete(grp.name, null, $event)">删除全部版本</button>
          </div>

          <!-- 方法论 -->
          <div v-if="grp.latest.method" class="section">
            <div class="section-title">方法论</div>
            <pre>{{ grp.latest.method }}</pre>
          </div>

          <!-- 步骤 -->
          <div v-if="(grp.latest.steps || []).length" class="section">
            <div class="section-title">步骤 ({{ grp.latest.steps.length }})</div>
            <div v-for="st in grp.latest.steps" :key="st.id" class="step-item">
              <span class="step-id">{{ st.id }}</span>
              <span class="step-tool" v-if="st.tool">🔧 {{ st.tool }}</span>
              <span class="step-name">{{ st.name || st.id }}</span>
              <span v-if="(st.depends_on||[]).length" class="step-deps">
                ← {{ st.depends_on.join(', ') }}
              </span>
            </div>
          </div>

          <!-- 元信息 -->
          <div class="meta">
            <span v-if="grp.latest.author">作者: {{ grp.latest.author }}</span>
            <span v-if="grp.latest.created_at">创建: {{ formatTime(grp.latest.created_at) }}</span>
          </div>
        </div>
      </div>
    </div>
    <div v-if="recentLearned" class="toast">
      ✨ 已学会新技能: <strong>{{ recentLearned.name }}</strong> v{{ recentLearned.version }}
    </div>
  </div>
</template>

<script>
import { skillsApi } from '../api/client'  // C-01

export default {
  name: 'SkillManager',
  props: {
    skills: { type: Array, default: () => [] },
    loading: { type: Boolean, default: false },
    recentLearned: { type: Object, default: null },
  },
  emits: ['reload'],
  data() {
    return { expanded: {} }
  },
  computed: {
    grouped() {
      const map = new Map()
      for (const s of (this.skills || [])) {
        if (!map.has(s.name)) map.set(s.name, [])
        map.get(s.name).push(s)
      }
      const out = []
      for (const [name, list] of map) {
        list.sort((a, b) => (b.version || '').localeCompare(a.version || ''))
        out.push({ name, versions: list, latest: list[0] })
      }
      out.sort((a, b) => a.name.localeCompare(b.name))
      return out
    },
  },
  methods: {
    reload() { this.$emit('reload') },
    toggleCard(name) { this.expanded[name] = !this.expanded[name] },
    // 质量徽章(docs/14 §2.4):这个技能到底靠不靠谱
    qualityOf(name) {
      const latest = this.grouped.find((g) => g.name === name)
      return latest && latest.latest ? latest.latest.quality : null
    },
    qualityText(name) {
      const q = this.qualityOf(name)
      if (!q) return ''
      if (q.demoted) return '已降级'
      const rate = q.overall_pass_rate
      if (rate === null || rate === undefined) return ''
      return `通过率 ${Math.round(rate * 100)}%`
    },
    qualityTitle(name) {
      const q = this.qualityOf(name)
      if (!q) return ''
      const parts = []
      if (q.sample_pass_rate !== null && q.sample_pass_rate !== undefined) {
        parts.push(`验收样例 ${Math.round(q.sample_pass_rate * 100)}%`)
      }
      if (q.usage_pass_rate !== null && q.usage_pass_rate !== undefined) {
        parts.push(`线上采纳 ${Math.round(q.usage_pass_rate * 100)}%`)
      }
      if (q.demote_reason) parts.push(q.demote_reason)
      return parts.join(' · ')
    },
    formatTime(t) {
      if (!t) return ''
      try {
        const d = new Date(t)
        return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
      } catch { return t }
    },
    async confirmDelete(name, version, ev) {
      ev.stopPropagation()
      const label = version ? `${name}@${version}` : `所有 ${name} 版本`
      if (!confirm(`确定删除 ${label} ?`)) return
      try {
        await skillsApi.remove(name, version)
        this.reload()
      } catch (e) {
        alert('删除失败: ' + e.message)
      }
    },
  },
}
</script>

<style scoped>
.skill-manager {
  padding: 2px 0;
}
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
}
.header-row h4 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
}
.actions {
  display: flex;
  gap: 4px;
}
.reload {
  background: var(--surface);
  border: 1px solid var(--border);
  color: var(--text-2);
  padding: 5px 10px;
  border-radius: 8px;
  font-size: 12px;
  transition: background 0.15s;
}
.reload:hover:not(:disabled) {
  background: var(--surface-2);
}
.reload:disabled {
  opacity: 0.5;
}
.empty {
  color: var(--text-3);
  padding: 16px;
  text-align: center;
  font-size: 12.5px;
}
.skill-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-left: 3px solid var(--primary-border);
  border-radius: var(--radius);
  padding: 11px 12px;
  margin-bottom: 8px;
  transition: border-color 0.15s, box-shadow 0.15s;
}
.skill-card:hover {
  border-color: var(--border-strong);
}
.skill-card.expanded {
  border-left-color: var(--primary);
  box-shadow: var(--shadow-sm);
}
.skill-card-header {
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  user-select: none;
}
.skill-name {
  font-weight: 600;
  font-size: 13px;
  color: var(--text);
}
.version-badge {
  font-size: 10px;
  padding: 2px 7px;
  border-radius: 999px;
  background: var(--primary-soft);
  color: var(--primary);
}
.skill-source {
  font-size: 10px;
  padding: 2px 7px;
  border-radius: 999px;
}
.skill-source.builtin { background: var(--success-soft); color: var(--success); }
.skill-source.taught { background: var(--warn-soft); color: var(--warn); }
.skill-source.imported { background: var(--info-soft); color: var(--info); }
/* 质量徽章:通过率 / 已降级 */
.quality-badge {
  font-size: 10px;
  padding: 2px 7px;
  border-radius: 999px;
  background: var(--success-soft);
  color: var(--success);
  cursor: help;
}
.quality-badge.demoted {
  background: var(--danger-soft);
  color: var(--danger);
}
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
.patterns {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin: 6px 0 2px;
}
.pattern {
  font-size: 10.5px;
  padding: 2px 7px;
  background: var(--purple-soft);
  color: var(--purple);
  border-radius: 999px;
}
.detail {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
  font-size: 12px;
}
.section {
  margin: 10px 0;
}
.section-title {
  font-size: 10.5px;
  font-weight: 600;
  color: var(--text-3);
  letter-spacing: 0.4px;
  margin-bottom: 5px;
}
.section pre {
  margin: 0;
  padding: 9px 10px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--text-2);
  white-space: pre-wrap;
  font-family: var(--font);
}
.version-list {
  margin: 6px 0;
}
.version-row {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 7px;
  border-radius: 7px;
  font-size: 12px;
}
.version-row.active {
  background: var(--primary-soft);
}
.version-no {
  font-weight: 600;
  font-family: var(--mono);
  color: var(--text);
}
.latest-tag {
  font-size: 9.5px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--success-soft);
  color: var(--success);
}
.version-time {
  font-size: 10.5px;
  color: var(--text-3);
  margin-left: auto;
}
.version-source {
  font-size: 9.5px;
  padding: 1px 6px;
  border-radius: 999px;
}
.version-source.builtin { background: var(--success-soft); color: var(--success); }
.version-source.taught { background: var(--warn-soft); color: var(--warn); }
.del-btn {
  background: transparent;
  color: var(--text-3);
  border: none;
  width: 22px;
  height: 22px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 11px;
}
.del-btn:hover {
  background: var(--danger-soft);
  color: var(--danger);
}
.del-all {
  margin-top: 6px;
  background: transparent;
  color: var(--danger);
  border: 1px solid #fecaca;
  padding: 5px 10px;
  border-radius: 8px;
  cursor: pointer;
  font-size: 11px;
}
.del-all:hover {
  background: var(--danger-soft);
}
.step-item {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 0;
  font-size: 12px;
}
.step-id {
  font-family: var(--mono);
  color: var(--primary);
}
.step-tool {
  font-size: 10px;
  padding: 1px 6px;
  background: var(--info-soft);
  border-radius: 999px;
  color: var(--info);
}
.step-name {
  color: var(--text-2);
}
.step-deps {
  font-size: 10px;
  color: var(--text-3);
  margin-left: auto;
}
.meta {
  font-size: 10.5px;
  color: var(--text-3);
  display: flex;
  gap: 12px;
  margin-top: 8px;
}
.toast {
  position: fixed;
  bottom: 28px;
  left: 50%;
  transform: translateX(-50%);
  background: var(--text);
  color: #fff;
  padding: 10px 18px;
  border-radius: 999px;
  font-size: 12.5px;
  box-shadow: var(--shadow);
  animation: slideUp 0.25s ease;
  z-index: 100;
}
@keyframes slideUp {
  from { transform: translate(-50%, 10px); opacity: 0; }
  to { transform: translate(-50%, 0); opacity: 1; }
}
</style>
