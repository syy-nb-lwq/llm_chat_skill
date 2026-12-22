<template>
  <div class="patch-review">
    <div class="header-row">
      <h4>改进建议</h4>
      <div class="actions">
        <button class="reload" @click="loadPatches" :disabled="loading">↻ 刷新</button>
      </div>
    </div>

    <!-- 统计信息 -->
    <div v-if="stats" class="stats-bar">
      <span class="stat">
        <span class="stat-num">{{ stats.total_failures }}</span>
        <span class="stat-label">失败记录</span>
      </span>
      <span class="stat">
        <span class="stat-num">{{ stats.total_successes }}</span>
        <span class="stat-label">成功记录</span>
      </span>
      <span class="stat highlight">
        <span class="stat-num">{{ stats.pending_patches }}</span>
        <span class="stat-label">待审阅</span>
      </span>
    </div>

    <div v-if="loading" class="empty">加载中...</div>
    <div v-else-if="patches.length === 0" class="empty">暂无待审阅的改进建议</div>

    <div v-for="patch in patches" :key="patch.id" class="patch-card">
      <div class="patch-header">
        <span class="patch-target">{{ patch.target_skill || '通用' }}</span>
        <span class="patch-type" :class="patch.patch_type">{{ patch.patch_type }}</span>
        <span class="patch-confidence" :class="confidenceClass(patch.confidence)">
          {{ Math.round(patch.confidence * 100) }}%
        </span>
        <!-- M3-05:风险等级 -->
        <span class="patch-risk" :class="riskClass(patch.risk_level)">
          风险:{{ riskLabel(patch.risk_level) }}
        </span>
        <span class="patch-time">{{ formatTime(patch.timestamp) }}</span>
      </div>

      <div class="patch-diagnosis">
        <div class="label">诊断</div>
        <p>{{ patch.diagnosis }}</p>
      </div>

      <!-- M3-05:自动发布被拦下的原因 -->
      <div v-if="patch.blocked_reason" class="patch-blocked">
        <div class="label">自动发布已拦截</div>
        <p>{{ patch.blocked_reason }}</p>
      </div>

      <!-- M3-05:回归样例校验结果 -->
      <div v-if="patch.validation" class="patch-validation">
        <div class="label">
          回归校验 {{ patch.validation.passed }}/{{ patch.validation.total }}
          <span v-if="patch.validation.has_regression === false" class="no-regression">无回归样例</span>
        </div>
        <ul v-if="patch.validation.cases && patch.validation.cases.length">
          <li v-for="c in patch.validation.cases" :key="c.name" :class="c.passed ? 'ok' : 'fail'">
            {{ c.passed ? '✓' : '✕' }} {{ c.name }}
            <span v-if="!c.passed" class="reason">{{ c.reason }}</span>
          </li>
        </ul>
        <ul v-if="patch.validation.static_issues && patch.validation.static_issues.length" class="issues">
          <li v-for="(issue, i) in patch.validation.static_issues" :key="i">⚠ {{ issue }}</li>
        </ul>
      </div>

      <div v-if="patch.suggestion" class="patch-suggestion">
        <div class="label">建议</div>
        <pre>{{ formatSuggestion(patch.suggestion) }}</pre>
      </div>

      <div class="patch-actions">
        <button class="approve-btn" @click="approve(patch.id)">✓ 批准</button>
        <button class="reject-btn" @click="reject(patch.id)">✕ 拒绝</button>
      </div>
    </div>
  </div>
</template>

<script>
import { memoryApi, patchesApi } from '../api/client'  // C-01

export default {
  name: 'PatchReview',
  data() {
    return {
      patches: [],
      stats: null,
      loading: false,
    }
  },
  mounted() {
    this.loadPatches()
    this.loadStats()
  },
  methods: {
    async loadPatches() {
      this.loading = true
      try {
        const data = await patchesApi.list()
        this.patches = data.patches || []
      } catch (e) {
        console.error('加载 patches 失败:', e)
      } finally {
        this.loading = false
      }
    },

    async loadStats() {
      try {
        this.stats = await memoryApi.stats()
      } catch (e) {
        console.error('加载统计失败:', e)
      }
    },

    async approve(patchId) {
      try {
        const data = await patchesApi.approve(patchId)
        this.loadPatches()
        this.loadStats()
        // 回归样例没过时给出提示(发布已执行,但风险偏高)
        const failed = (data.validation?.cases || []).filter(c => !c.passed)
        if (failed.length) {
          alert(
            '已发布,但有回归样例未通过:\n' +
            failed.map(c => `${c.name}: ${c.reason}`).join('\n')
          )
        }
      } catch (e) {
        // 后端会返回结构化的校验失败原因，优先展示 detail
        let msg = e.message
        if (e.body) {
          try {
            const parsed = JSON.parse(e.body)
            const detail = parsed.detail || {}
            msg = detail.message || (typeof detail === 'string' ? detail : e.message)
            if (detail.issues) msg += '\n' + detail.issues.join('\n')
          } catch (ignored) { /* 不是 JSON,用 e.message */ }
        }
        alert('批准失败: ' + msg)
      }
    },

    async reject(patchId) {
      try {
        await patchesApi.reject(patchId)
        this.loadPatches()
      } catch (e) {
        alert('拒绝失败: ' + e.message)
      }
    },

    formatTime(t) {
      if (!t) return ''
      try {
        const d = new Date(t)
        return d.toLocaleString('zh-CN', {
          month: '2-digit',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
        })
      } catch {
        return t
      }
    },

    formatSuggestion(suggestion) {
      if (typeof suggestion === 'string') return suggestion
      return JSON.stringify(suggestion, null, 2)
    },

    confidenceClass(confidence) {
      if (confidence >= 0.9) return 'high'
      if (confidence >= 0.7) return 'medium'
      return 'low'
    },

    // M3-05:风险等级
    riskLabel(risk) {
      if (risk === 'low') return '低'
      if (risk === 'medium') return '中'
      if (risk === 'high') return '高'
      return '未知'
    },

    riskClass(risk) {
      if (risk === 'low') return 'low'
      if (risk === 'medium') return 'medium'
      if (risk === 'high') return 'high'
      return 'unknown'
    },
  },
}
</script>

<style scoped>
.patch-review {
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
.stats-bar {
  display: flex;
  gap: 16px;
  padding: 10px 14px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  margin-bottom: 12px;
}
.stat {
  display: flex;
  flex-direction: column;
  align-items: center;
}
.stat-num {
  font-size: 19px;
  font-weight: 600;
  color: var(--primary);
  line-height: 1.2;
}
.stat.highlight .stat-num {
  color: var(--warn);
}
.stat-label {
  font-size: 10.5px;
  color: var(--text-3);
  margin-top: 2px;
}
.empty {
  color: var(--text-3);
  padding: 18px;
  text-align: center;
  font-size: 12.5px;
}
.patch-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-left: 3px solid var(--warn);
  border-radius: var(--radius);
  padding: 11px 12px;
  margin-bottom: 10px;
}
.patch-header {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
.patch-target {
  font-weight: 600;
  font-size: 13px;
  color: var(--text);
}
.patch-type {
  font-size: 10px;
  padding: 2px 7px;
  border-radius: 999px;
  background: var(--surface-3);
  color: var(--text-2);
}
.patch-type.improve_skill { background: var(--info-soft); color: var(--info); }
.patch-type.fix_method { background: var(--purple-soft); color: var(--purple); }
.patch-type.new_skill { background: var(--success-soft); color: var(--success); }
.patch-confidence {
  font-size: 10.5px;
  padding: 2px 8px;
  border-radius: 999px;
  font-weight: 500;
}
.patch-confidence.high { background: var(--success-soft); color: var(--success); }
.patch-confidence.medium { background: var(--warn-soft); color: var(--warn); }
.patch-confidence.low { background: var(--danger-soft); color: var(--danger); }
.patch-time {
  font-size: 10.5px;
  color: var(--text-3);
  margin-left: auto;
}
/* 风险等级 */
.patch-risk {
  font-size: 10px;
  padding: 2px 8px;
  border-radius: 999px;
  font-weight: 500;
}
.patch-risk.low { background: var(--success-soft); color: var(--success); }
.patch-risk.medium { background: var(--warn-soft); color: var(--warn); }
.patch-risk.high { background: var(--danger-soft); color: var(--danger); }
.patch-risk.unknown { background: var(--surface-3); color: var(--text-3); }
/* 拦截原因与回归校验 */
.patch-blocked {
  margin-top: 8px;
  padding: 8px 10px;
  background: var(--danger-soft);
  border-radius: 8px;
}
.patch-blocked p {
  margin: 0;
  font-size: 11.5px;
  color: var(--danger);
  line-height: 1.55;
}
.patch-validation {
  margin-top: 8px;
  padding: 8px 10px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 8px;
}
.patch-validation ul {
  margin: 0;
  padding-left: 14px;
  list-style: none;
}
.patch-validation li {
  font-size: 11.5px;
  line-height: 1.65;
}
.patch-validation li.ok {
  color: var(--success);
}
.patch-validation li.fail {
  color: var(--danger);
}
.patch-validation ul.issues li {
  color: var(--warn);
}
.patch-validation .reason {
  color: var(--text-3);
  margin-left: 4px;
}
.no-regression {
  margin-left: 6px;
  color: var(--danger);
}
.label {
  font-size: 10.5px;
  font-weight: 600;
  color: var(--text-3);
  letter-spacing: 0.4px;
  margin-bottom: 4px;
}
.patch-diagnosis p {
  margin: 0;
  font-size: 12.5px;
  color: var(--text-2);
  line-height: 1.6;
}
.patch-suggestion {
  margin-top: 8px;
}
.patch-suggestion pre {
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
  max-height: 140px;
  overflow-y: auto;
}
.patch-actions {
  display: flex;
  gap: 8px;
  margin-top: 10px;
  justify-content: flex-end;
}
.approve-btn,
.reject-btn {
  padding: 6px 14px;
  border-radius: 8px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  border: 1px solid transparent;
}
.approve-btn {
  background: var(--success-soft);
  color: var(--success);
  border-color: #bbf7d0;
}
.approve-btn:hover {
  background: #bbf7d0;
}
.reject-btn {
  background: transparent;
  color: var(--danger);
  border-color: #fecaca;
}
.reject-btn:hover {
  background: var(--danger-soft);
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
.actions {
  display: flex;
  gap: 4px;
}
</style>
