<template>
  <div class="evolution-dashboard">
    <div class="header-row">
      <h4>进化状态</h4>
      <div class="actions">
        <button class="reload" @click="refresh" :disabled="loading">刷新</button>
        <button class="reflect-btn" @click="requestReflection" :disabled="loading || !selfEvolutionEnabled">
          立即复盘
        </button>
      </div>
    </div>

    <div class="feature-toggle">
      <label>
        <input type="checkbox" v-model="selfEvolutionEnabled" @change="toggleFeature" />
        <span>启用自我进化</span>
      </label>
      <p class="hint">开启后系统会记录失败经验并生成改进建议。</p>
    </div>

    <div v-if="error" class="error">{{ error }}</div>

    <div class="stats-grid">
      <div class="stat-card failures">
        <div class="stat-value">{{ stats?.total_failures || 0 }}</div>
        <div class="stat-label">失败记录</div>
      </div>
      <div class="stat-card successes">
        <div class="stat-value">{{ stats?.total_successes || 0 }}</div>
        <div class="stat-label">成功记录</div>
      </div>
      <div class="stat-card patches">
        <div class="stat-value">{{ stats?.pending_patches || 0 }}</div>
        <div class="stat-label">待审建议</div>
      </div>
      <div class="stat-card reflections">
        <div class="stat-value">{{ reflectionReports.length }}</div>
        <div class="stat-label">复盘报告</div>
      </div>
    </div>

    <div v-if="reflectionReports.length > 0" class="section">
      <h5>近期复盘报告</h5>
      <div v-for="report in reflectionReports" :key="report.id" class="report-card">
        <div class="report-header">
          <span class="report-id">{{ report.id }}</span>
          <span class="report-trigger">{{ formatTrigger(report.trigger_reason) }}</span>
          <span class="report-time">{{ formatTime(report.timestamp) }}</span>
        </div>

        <div v-if="report.high_freq_failures?.length" class="report-section">
          <div class="section-title">高频失败场景</div>
          <div v-for="item in report.high_freq_failures" :key="item.scenario" class="failure-item">
            <span class="scenario">{{ item.scenario }}</span>
            <span class="count">{{ item.count }} 次</span>
            <span class="diagnosis">{{ item.common_diagnosis }}</span>
          </div>
        </div>

        <div v-if="report.skill_suggestions?.length" class="report-section">
          <div class="section-title">技能优化建议</div>
          <div v-for="(item, idx) in report.skill_suggestions" :key="idx" class="suggestion-item">
            <span class="target">{{ item.target_skill }}</span>
            <span class="recommendation">{{ item.recommendation }}</span>
          </div>
        </div>
      </div>
    </div>

    <div v-else class="empty">暂无复盘报告</div>

    <div class="quick-actions">
      <h5>快速操作</h5>
      <div class="action-buttons">
        <button @click="exportData" class="action-btn">导出数据</button>
      </div>
    </div>
  </div>
</template>

<script>
import { featuresApi, memoryApi, reflectionsApi } from '../api/client'

export default {
  name: 'EvolutionDashboard',
  data() {
    return {
      selfEvolutionEnabled: false,
      stats: null,
      reflectionReports: [],
      loading: false,
      error: '',
    }
  },
  mounted() {
    this.refresh()
  },
  methods: {

    async refresh() {
      this.loading = true
      this.error = ''
      try {
        const [featureData, statsData] = await Promise.all([
          featuresApi.list(),
          memoryApi.stats(),
        ])

        this.selfEvolutionEnabled = !!featureData.self_evolution_enabled
        this.stats = statsData

        await this.loadReflectionReports()
      } catch (e) {
        this.error = `刷新失败: ${e.message}`
      } finally {
        this.loading = false
      }
    },

    async loadReflectionReports() {
      if (!this.selfEvolutionEnabled) {
        this.reflectionReports = []
        return
      }

      try {
        const data = await reflectionsApi.list()
        this.reflectionReports = data.reflections || []
      } catch (e) {
        // 403 = 自演化关闭，不该当成错误弹给用户
        if (e.status === 403) {
          this.reflectionReports = []
          return
        }
        throw e
      }
    },

    async toggleFeature() {
      this.loading = true
      this.error = ''
      try {
        const data = await featuresApi.toggleSelfEvolution(this.selfEvolutionEnabled, true)
        this.selfEvolutionEnabled = !!data.self_evolution_enabled
        await this.loadReflectionReports()
      } catch (e) {
        this.error = `更新开关失败: ${e.message}`
        this.selfEvolutionEnabled = !this.selfEvolutionEnabled
      } finally {
        this.loading = false
      }
    },

    async requestReflection() {
      this.loading = true
      this.error = ''
      try {
        await reflectionsApi.request()
        await this.refresh()
      } catch (e) {
        this.error = `请求复盘失败: ${e.message}`
      } finally {
        this.loading = false
      }
    },

    async exportData() {
      try {
        const data = {
          stats: this.stats,
          reports: this.reflectionReports,
          exportTime: new Date().toISOString(),
        }
        const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
        const url = URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = url
        a.download = `evolution-data-${new Date().toISOString().split('T')[0]}.json`
        a.click()
        URL.revokeObjectURL(url)
      } catch (e) {
        this.error = `导出失败: ${e.message}`
      }
    },

    formatTime(value) {
      if (!value) return ''
      try {
        return new Date(value).toLocaleString('zh-CN', {
          month: '2-digit',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
        })
      } catch {
        return value
      }
    },

    formatTrigger(reason) {
      if (!reason) return ''
      if (reason.startsWith('same_scenario')) return '同场景重复失败'
      return {
        high_failure_count: '失败过多',
        user_request: '用户请求',
      }[reason] || reason
    },
  },
}
</script>

<style scoped>
.evolution-dashboard {
  padding: 2px 0;
}
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 12px;
}
.header-row h4 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
}
.feature-toggle {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 11px 12px;
  margin-bottom: 12px;
}
.feature-toggle label {
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  font-weight: 500;
  font-size: 12.5px;
  color: var(--text);
}
.feature-toggle input {
  accent-color: var(--primary);
  width: 15px;
  height: 15px;
}
.hint {
  margin: 5px 0 0 23px;
  font-size: 11px;
  color: var(--text-3);
}
.error {
  margin-bottom: 12px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--danger-soft);
  color: var(--danger);
  font-size: 12px;
}
.stats-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 8px;
  margin-bottom: 16px;
}
.stat-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 12px 10px;
  text-align: center;
}
.stat-value {
  font-size: 22px;
  font-weight: 600;
  color: var(--primary);
  line-height: 1.2;
}
.stat-label {
  font-size: 10.5px;
  color: var(--text-3);
  margin-top: 2px;
}
.stat-card.failures .stat-value { color: var(--danger); }
.stat-card.successes .stat-value { color: var(--success); }
.stat-card.patches .stat-value { color: var(--warn); }
.stat-card.reflections .stat-value { color: var(--info); }
.section h5,
.quick-actions h5 {
  margin: 0 0 8px;
  font-size: 10.5px;
  font-weight: 600;
  color: var(--text-3);
  letter-spacing: 0.4px;
}
.report-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-left: 3px solid var(--info);
  border-radius: var(--radius);
  padding: 10px 12px;
  margin-bottom: 8px;
}
.report-header {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  font-size: 10.5px;
  color: var(--text-3);
}
.report-id {
  font-family: var(--mono);
  color: var(--primary);
}
.report-trigger {
  background: var(--info-soft);
  color: var(--info);
  padding: 2px 7px;
  border-radius: 999px;
}
.report-time {
  margin-left: auto;
}
.section-title {
  font-size: 10px;
  font-weight: 600;
  color: var(--text-3);
  letter-spacing: 0.4px;
  margin-bottom: 4px;
}
.failure-item,
.suggestion-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
  font-size: 12px;
  flex-wrap: wrap;
}
.scenario,
.target {
  font-weight: 500;
  color: var(--danger);
}
.suggestion-item .target {
  color: var(--primary);
}
.count {
  background: var(--danger-soft);
  color: var(--danger);
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 10px;
}
.diagnosis,
.recommendation {
  color: var(--text-2);
  font-size: 11.5px;
}
.empty {
  color: var(--text-3);
  padding: 14px 0;
  font-size: 12.5px;
  text-align: center;
}
.action-buttons {
  display: flex;
  gap: 8px;
}
.action-btn,
.reload,
.reflect-btn {
  background: var(--surface);
  border: 1px solid var(--border);
  color: var(--text-2);
  padding: 6px 12px;
  border-radius: 8px;
  cursor: pointer;
  font-size: 12px;
  transition: background 0.15s;
}
.action-btn:hover,
.reload:hover:not(:disabled) {
  background: var(--surface-2);
}
.reflect-btn {
  background: var(--primary-soft);
  border-color: var(--primary-border);
  color: var(--primary);
  font-weight: 500;
}
.reflect-btn:hover:not(:disabled) {
  background: #e0e7ff;
}
.actions {
  display: flex;
  gap: 4px;
}
.reload:disabled,
.reflect-btn:disabled {
  opacity: 0.5;
}
</style>
