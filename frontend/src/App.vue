<template>
  <div class="app-container">
    <header class="header">
      <div class="brand">
        <button class="mobile-nav" type="button" aria-controls="sidebar" :aria-expanded="menuOpen"
                :aria-label="menuOpen ? '返回对话' : '打开菜单'" @click="menuOpen = !menuOpen">
          <svg viewBox="0 0 20 20" width="20" height="20" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" fill="none" aria-hidden="true">
            <path :d="menuOpen ? 'M5 5l10 10M5 15L15 5' : 'M3 5h14M3 10h14M3 15h14'" />
          </svg>
        </button>
        <div class="brand-mark">SA</div>
        <div class="brand-text">
          <h1>Skill Agent</h1>
          <span class="brand-sub">本地中文智能助手 · 自演化技能系统</span>
        </div>
      </div>
      <span class="status" :class="{ connected: isConnected }">
        <i class="dot"></i>{{ isConnected ? '已连接' : '未连接' }}
      </span>
    </header>

    <main class="main-content" :class="{ 'menu-open': menuOpen }" @keydown.esc="menuOpen = false">
      <aside id="sidebar" class="sidebar">
        <div class="sidebar-tabs">
          <button :class="{ active: activeTab === 'sessions' }" @click="activeTab = 'sessions'">💬 对话</button>
          <button :class="{ active: activeTab === 'tools' }" @click="activeTab = 'tools'">🔧 工具</button>
          <button :class="{ active: activeTab === 'skills' }" @click="activeTab = 'skills'">📘 技能</button>
          <button :class="{ active: activeTab === 'flow' }" @click="activeTab = 'flow'">🔀 流转</button>
          <button :class="{ active: activeTab === 'memory' }" @click="activeTab = 'memory'">🧠 记忆</button>
          <button :class="{ active: activeTab === 'patches' }" @click="activeTab = 'patches'">✨ 进化</button>
          <button :class="{ active: activeTab === 'dashboard' }" @click="activeTab = 'dashboard'">📈 仪表盘</button>
        </div>

        <div v-show="activeTab === 'sessions'" class="sidebar-content">
          <SessionList
            :sessions="sessions"
            :active-id="activeSessionId"
            :busy="busy"
            :loading="sessionsLoading"
            @select="selectSession"
            @create="createSession"
            @remove="removeSession"
          />
        </div>
        <div v-show="activeTab === 'tools'" class="sidebar-content">
          <ToolList :tools="tools" />
        </div>
        <div v-show="activeTab === 'skills'" class="sidebar-content">
          <SkillDrafts @approved="loadData" />
          <SkillManager
            :skills="skills"
            :loading="loading"
            :recent-learned="recentLearned"
            @reload="loadData"
          />
        </div>
        <div v-show="activeTab === 'flow'" class="sidebar-content">
          <FlowPanel :turns="turns" />
        </div>
        <div v-show="activeTab === 'memory'" class="sidebar-content">
          <MemoryPanel />
        </div>
        <div v-show="activeTab === 'patches'" class="sidebar-content">
          <PatchReview />
        </div>
        <div v-show="activeTab === 'dashboard'" class="sidebar-content">
          <EvolutionDashboard />
        </div>
      </aside>

      <ChatPanel
        :connected="isConnected"
        :messages="messages"
        :busy="busy"
        :activity="activity"
        :turn-start="currentTurn?.start || 0"
        :session-id="activeSessionId"
        @send="onSend"
        :has-older="!!historyCursor"
        @older="loadHistory(historyCursor)"
        @cancel="cancelTurn"
        @decision="onDecisionChoice"
        @new-session="createSession"
        @feedback="sendFeedback"
      />
    </main>
  </div>
</template>

<script>
import { wsService } from './websocket'
import { EV } from './events'
import { sessionApi, skillsApi, toolsApi } from './api/client'
import ToolList from './components/ToolList.vue'
import SkillManager from './components/SkillManager.vue'
import SkillDrafts from './components/SkillDrafts.vue'
import FlowPanel from './components/FlowPanel.vue'
import ChatPanel from './components/ChatPanel.vue'
import { turnProgress } from './turnProgress.js'
import PatchReview from './components/PatchReview.vue'
import EvolutionDashboard from './components/EvolutionDashboard.vue'
import MemoryPanel from './components/MemoryPanel.vue'
import SessionList from './components/SessionList.vue'

export default {
  name: 'App',
  components: { ToolList, SkillManager, SkillDrafts, FlowPanel, ChatPanel, PatchReview, EvolutionDashboard, MemoryPanel, SessionList },
  data() {
    return {
      isConnected: false,
      menuOpen: false,
      activeTab: 'sessions',  // 默认显示会话列表（打开就想接着上次，或者开新的）
      tools: [],
      skills: [],
      messages: [],
      turns: [],
      currentTurn: null,
      pendingIndex: -1,
      // 本轮是否已发出、还没收尾。**不能只靠 pendingIndex**：
      // onSend 会把它置 -1，首个 message_delta 到达前（意图判别 + 规划，
      // 几秒到几十秒）busy 是 false —— 这时切会话，旧轮的 delta 会灌进新会话。
      turnInFlight: false,
      historyVersion: 0,
      historyCursor: null,
      listVersion: 0,
      historyTimer: null,
      loading: false,
      recentLearned: null,
      // 会话列表：库里有什么就显示什么（新→旧）
      sessions: [],
      sessionsLoading: false,
      // 当前会话 id。**必须放在 data 里**，不能算成 computed ——
      // wsService.session 是普通对象，改了不会触发 Vue 重新渲染
      activeSessionId: '',
      // 所有通过 _on 注册的 [event, handler]，卸载时统一 off
      _wsHandlers: [],
    }
  },
  computed: {
    /** 有一轮回答正在流式输出（pendingIndex 指向那条空助手气泡），或已发出还没收尾 */
    busy() {
      return this.turnInFlight || this.pendingIndex >= 0
    },
    activity() {
      return this.currentTurn?.steps || []
    },
  },
  mounted() {
    this.initWebSocket()
    this.loadData()
  },
  beforeUnmount() {
    this.invalidateHistory()
    // 原来只注销 3 个（而且注册用的是匿名箭头，off 根本对不上）——
    // 现在所有监听都经 _on 登记，卸载时统一摘掉。
    this._wsHandlers.forEach(([event, handler]) => wsService.off(event, handler))
    this._wsHandlers.length = 0
  },
  methods: {
    /** 注册一个 ws 事件监听并登记，卸载时统一 off。 */
    _on(event, handler) {
      wsService.on(event, handler)
      this._wsHandlers.push([event, handler])
    },

    async loadData() {
      this.loading = true
      try {
        const [toolsData, skillsData] = await Promise.all([
          toolsApi.list(),
          skillsApi.list(),
        ])
        this.tools = toolsData.tools || []
        this.skills = skillsData.skills || []
      } catch (e) {
        console.error('Load data failed:', e)
      } finally {
        this.loading = false
      }
    },

    // 恢复本会话的历史消息（刷新页面后不丢对话）
    //
    // 会话内容是全量保留在后端的（docs/13：短期记忆 = 会话内容，不按 TTL 清理），
    // 所以这里只是“把已有的读回来”，不是重新生成。
    invalidateHistory() {
      this.historyVersion++
      clearTimeout(this.historyTimer)
    },

    async loadHistory(beforeSeq = 0) {
      this.invalidateHistory()
      const version = this.historyVersion
      const session = wsService.session
      if (!session || !session.session_id) return
      try {
        const data = await sessionApi.messages(session.session_id, 200, beforeSeq)
        if (version !== this.historyVersion || session.session_id !== this.activeSessionId || this.busy) return
        const restored = (data.messages || [])
          .filter((m) => m.role === 'user' || m.role === 'assistant')
          .map((m) => ({
            role: m.role,
            content: m.content || '',
            images: m.images || [],
            usage: m.usage,
            artifacts: m.artifacts || [],
          }))
        this.historyCursor = data.next_before_seq
        this.messages = beforeSeq ? [...restored, ...this.messages] : restored
        // 重连时上一轮可能还在服务端执行，等落库后再读一次。
        if (data.busy && !beforeSeq) this.historyTimer = setTimeout(() => this.loadHistory(), 1500)
      } catch (e) {
        // 404/400 都只是“还没历史”，不打扰用户
        if (e.status === 404 || e.status === 400) return
        console.warn('[History] 恢复失败:', e)
      }
    },

    initWebSocket() {
      this._on(EV.CONNECTED, (payload) => {
        this.isConnected = true
        // 身份签发后立刻恢复历史 —— 否则一刷新页面，之前的对话就“消失”了。
        // 会话内容本来就是全量保留在 memory/sessions.db 里的，
        // 只是前端从来没去取过。
        //
        // **切换会话也走这里**：`switchSession` 会让服务端重新签发身份并发
        // connected，所以 activeSessionId / 历史 / 列表三处一起刷新。
        this.activeSessionId = (payload && payload.session_id) || ''
        this.loadHistory()
        this.loadSessions()
      })
      this._on(EV.DISCONNECTED, () => {
        this.invalidateHistory()
        this.pendingIndex = -1
        this.endTurn()
        this.isConnected = false
        // 断线后这一轮收不到 final 了，必须放开，否则再也切不了会话
        this.turnInFlight = false
      })

      this._on(EV.TURN_CANCELLED, (payload) => {
        if (payload.client_id !== wsService.session?.client_id) return
        this.addStep('cancelled', {})
        const msg = { role: 'system', content: '已停止生成。已提交的外部操作可能仍会生效。' }
        this.attachTurn(msg, payload)
        this.messages.push(msg)
        this.pendingIndex = -1
        this.turnInFlight = false
        this.endTurn()
      })
      this._on(EV.TURN_QUEUED, () => {
        if (this.busy) this.messages.push({ role: 'system', content: '正在排队，等待上一轮结束' })
      })

      // 流转事件
      this._on(EV.THINKING, (payload) => this.handleThinking(payload))
      this._on(EV.PLAN, (payload) => this.handlePlan(payload))
      this._on(EV.TOOL_CALL, (payload) => this.handleToolCall(payload))
      this._on(EV.TOOL_RESULT, (payload) => this.handleToolResult(payload))
      this._on(EV.TOOL_ERROR, (payload) => this.handleToolError(payload))

      // 消息事件
      this._on(EV.MESSAGE_DELTA, (payload) => this.handleMessageDelta(payload))
      this._on(EV.MESSAGE_FINAL, (payload) => this.handleMessageFinal(payload))

      // 技能学习事件
      this._on(EV.SKILL_LEARNED, (payload) => this.handleSkillLearned(payload))

      // 目标循环 / 子智能体 / 反馈确认 / 教学交互
      //
      // 这些事件后端一直在推，但前端从没监听 —— 多轮任务走到第几轮、
      // 子智能体派了几个、反馈有没有被收到，界面上完全看不到。
      // 统一收进当前轮次的步骤流（FlowPanel 对步骤是通用渲染，无需改布局）。
      this._on(EV.GOAL_ROUND, (payload) => this.addStep('goal_round', payload))
      this._on(EV.GOAL_CONTINUE, (payload) => this.addStep('goal_continue', payload))
      this._on(EV.GOAL_STOP, (payload) => this.addStep('goal_stop', payload))
      this._on(EV.GOAL_PREP_ONLY, (payload) => this.addStep('goal_prep_only', payload))
      this._on(EV.SUBAGENT_SPAWNED, (payload) => this.addStep('subagent_spawned', payload))
      this._on(EV.SUBAGENT_PROGRESS, (payload) => this.addStep('subagent_progress', payload))
      this._on(EV.SUBAGENT_DONE, (payload) => this.addStep('subagent_done', payload))
      this._on(EV.FEEDBACK_ACK, (payload) => this.addStep('feedback_ack', payload))
      this._on(EV.TEACHING_INTERACTIVE, (payload) => this.addStep('teaching_interactive', payload))

      // 意图不明时的澄清请求(带候选项)
      this._on(EV.CLARIFICATION_REQUEST, (payload) => this.handleClarification(payload))
      // 需要用户拍板的决策卡（docs/46）
      this._on(EV.DECISION_REQUEST, (payload) => this.handleDecisionRequest(payload))
      this._on(EV.DECISION_RESOLVED, (payload) => this.handleDecisionResolved(payload))

      // 错误
      this._on(EV.ERROR, (payload) => this.handleError(payload))

      wsService.connect()
    },

    // 开始新的对话轮次
    startTurn(traceId) {
      this.currentTurn = {
        trace_id: traceId,
        index: this.turns.length + 1,
        steps: [],
        start: Date.now(),
      }
    },

    // 气泡仅保留摘要，不把工具结果和参数长期挂在聊天区。
    attachTurn(message, payload) {
      if (payload.usage) message.usage = payload.usage
      if (!this.currentTurn) return
      const summary = turnProgress(this.currentTurn.steps)
      if (summary.rows.length || summary.outcome) {
        message.progress = summary
        message.elapsed = Date.now() - this.currentTurn.start
      }
    },

    // 结束当前轮次
    endTurn() {
      if (this.currentTurn) {
        this.currentTurn.duration_ms = Date.now() - this.currentTurn.start
        this.turns.unshift(this.currentTurn)
        if (this.turns.length > 10) this.turns.pop()
        this.currentTurn = null
      }
    },

    // 添加步骤到当前轮次
    addStep(event, payload) {
      if (!this.currentTurn) {
        this.startTurn('')
      }
      this.currentTurn.steps.push({ event, payload })
    },

    // ===== 事件处理 =====
    handleThinking(payload) {
      this.addStep('thinking', payload)
    },

    handlePlan(payload) {
      this.addStep('plan', payload)
      // 如果有 trace_id，更新当前轮次
      if (payload.trace_id && this.currentTurn) {
        this.currentTurn.trace_id = payload.trace_id
      }
    },

    handleToolCall(payload) {
      this.addStep('tool_call', payload)
    },

    handleToolResult(payload) {
      this.addStep('tool_result', payload)
    },

    handleToolError(payload) {
      this.addStep('tool_error', payload)
    },

    handleMessageDelta(payload) {
      if (this.currentTurn && !this.currentTurn.replying) {
        this.currentTurn.replying = true
        this.addStep('reply_started', {})
      }
      // 消息增量，添加到聊天区域
      if (this.pendingIndex < 0 || this.messages[this.pendingIndex]?.role !== 'assistant') {
        this.messages.push({ role: 'assistant', content: '' })
        this.pendingIndex = this.messages.length - 1
      }
      this.messages[this.pendingIndex].content += payload.delta || ''
    },

    handleMessageFinal(payload) {
      // 后端有些路径只发 message_final、不发任何 message_delta
      // （教学成功/教学追问/重试无历史/澄清兜底）。这些情况下 pendingIndex 仍是 -1，
      // 若直接跳过，回答就永远不显示 —— 和 handleMessageDelta 一样先建气泡。
      if (this.pendingIndex < 0 || this.messages[this.pendingIndex]?.role !== 'assistant') {
        if (payload.content) {
          this.messages.push({ role: 'assistant', content: '' })
          this.pendingIndex = this.messages.length - 1
        }
      }
      if (this.pendingIndex >= 0 && payload.content) {
        this.messages[this.pendingIndex].content = payload.content
        this.attachTurn(this.messages[this.pendingIndex], payload)
        // 带上 execution_id —— 前端靠它把 👍/👎 关联到具体那条回答
        this.messages[this.pendingIndex].execution_id = payload.execution_id || ''
        // 产物(文件/视频)—— 以前只在后端工作区里,用户看不到
        this.messages[this.pendingIndex].artifacts = payload.artifacts || []
      }
      if (payload.saved === false) {
        this.messages.push({ role: 'system', content: '本轮部分消息未能保存，刷新前请复制需要保留的内容。' })
      }
      this.pendingIndex = -1
      this.turnInFlight = false
      this.endTurn()
    },

    // 回答反馈(👍/👎):自演化最可靠的质量信号
    sendFeedback({ execution_id, accepted, comment }) {
      if (!execution_id) return
      wsService.feedback(execution_id, accepted, comment || '')
      // 本地回显:标上用户的选择
      const msg = this.messages.find(m => m.execution_id === execution_id)
      if (msg) {
        msg.feedback = accepted
        // Vue3 响应式:直接赋值即可(数组项是响应式的)
      }
    },

    handleError(payload) {
      const msg = { role: 'system', content: '错误: ' + (payload.message || '') }
      if (this.currentTurn) this.addStep('error', {})
      this.attachTurn(msg, payload)
      this.messages.push(msg)
      this.pendingIndex = -1
      this.turnInFlight = false
      this.endTurn()
    },

    // 澄清请求:把候选项挂到当前助手气泡上(前端渲染成可点选的按钮)
    handleClarification(payload) {
      this.addStep('clarification_request', {})
      const options = (payload && payload.options) || []
      if (this.pendingIndex >= 0 && this.messages[this.pendingIndex]?.role === 'assistant') {
        this.messages[this.pendingIndex].clarification = {
          question: payload.question || '',
          options,
        }
      } else {
        this.messages.push({
          role: 'assistant',
          content: (payload && payload.question) || '',
          clarification: { question: (payload && payload.question) || '', options },
        })
      }
    },

    // 决策卡:按 decision_id 幂等挂到当前助手气泡上（重连/重放不重复渲染）
    handleDecisionRequest(payload) {
      this.addStep('decision_request', {})
      const did = payload && payload.decision_id
      if (!did) return
      const exists = this.messages.some((m) => m.decision && m.decision.decision_id === did)
      if (exists) return
      const decision = {
        ...payload,
        options: (payload && payload.options) || [],
        resolved: false,
        resolvedLabel: '',
      }
      if (this.pendingIndex >= 0 && this.messages[this.pendingIndex]?.role === 'assistant') {
        this.$set
          ? this.$set(this.messages[this.pendingIndex], 'decision', decision)
          : (this.messages[this.pendingIndex].decision = decision)
      } else {
        this.messages.push({
          role: 'assistant',
          content: (payload && payload.question) || '',
          decision,
        })
      }
    },

    // 决策被消费:收起卡片并记入步骤流
    handleDecisionResolved(payload) {
      const did = payload && payload.decision_id
      const label = (payload && payload.choice_label) || '自定义意见'
      for (const m of this.messages) {
        if (m.decision && m.decision.decision_id === did) {
          m.decision.resolved = true
          m.decision.resolvedLabel = label
        }
      }
      this.addStep('decision_resolved', { decision_id: did, choice_label: label })
    },

    // 用户在决策卡片上点选或输入自己的意见
    onDecisionChoice(payload) {
      if (!payload || !payload.decision_id) return
      this.onSend(payload.label, [], {
        decision_id: payload.decision_id,
        option_id: payload.option_id || '',
      })
    },

    // 技能学习完成:展示 toast + 自动刷新技能列表 + 切到 skills 标签
    async handleSkillLearned(payload) {
      this.recentLearned = payload
      // 自动重载技能列表
      try { await this.loadData() } catch (e) { console.error(e) }
      // 切到技能标签,让用户看到新技能
      this.activeTab = 'skills'
      // 4 秒后清掉 toast
      setTimeout(() => { this.recentLearned = null }, 4000)
    },

    cancelTurn() {
      if (this.busy && this.isConnected) wsService.cancelTurn()
    },

    onSend(text, images, decisionMeta = null) {
      if (this.busy || !this.isConnected) return
      this.invalidateHistory()
      // images: 用户这一轮粘贴/上传的图片（只放路径，base64 由后端读文件时现拼）
      this.messages.push({ role: 'user', content: text, images: images || [] })
      this.pendingIndex = -1
      this.turnInFlight = true
      this.startTurn('')
      wsService.chat(text, images, decisionMeta)
    },

    // ===== 会话列表 =====

    /** 拉会话列表（新→旧）。每条带 title，标题由后端从首条用户消息生成 */
    async loadSessions() {
      const version = ++this.listVersion
      this.sessionsLoading = true
      try {
        const data = await sessionApi.list()
        if (version === this.listVersion) this.sessions = data.sessions || []
      } catch (e) {
        // 列表拉不到不影响聊天，只是侧栏空着
        console.warn('[Sessions] 列表加载失败:', e)
      } finally {
        if (version === this.listVersion) this.sessionsLoading = false
      }
    },

    /** 清掉当前这屏对话（不动库里的数据） */
    clearConversation() {
      this.menuOpen = false
      this.invalidateHistory()
      this.isConnected = false
      this.historyCursor = null
      this.messages = []
      this.turns = []
      this.currentTurn = null
      this.pendingIndex = -1
      this.turnInFlight = false
    },

    /**
     * 切到另一条会话。
     *
     * 换会话 = 让服务端按新 session_id 重新签发身份（`wsService.switchSession`），
     * 回来后 connected 事件会把历史装上。所以这里只负责"先把这屏清干净"。
     *
     * `busy` 时直接拒绝：一轮回答跑到一半就换会话，旧那轮的 delta 会推给
     * 同一个连接（topic 是按连接走的），新会话界面里会冒出上一条回答的尾巴。
     */
    async selectSession(sessionId) {
      this.menuOpen = false
      if (this.busy) return
      if (sessionId === this.activeSessionId) return
      this.clearConversation()
      // 乐观更新：不等服务端回包，列表高亮立刻跟着走
      this.activeSessionId = sessionId
      try {
        await wsService.switchSession(sessionId)
      } catch (e) {
        console.error('[Sessions] 切换失败:', e)
        this.messages.push({ role: 'system', content: '切换会话失败: ' + (e.message || e) })
      }
    },

    /** 开一条全新会话：不传 session_id，由服务端签发 */
    async createSession() {
      if (this.busy) return
      this.clearConversation()
      this.activeSessionId = ''
      try {
        await wsService.switchSession('')
      } catch (e) {
        console.error('[Sessions] 新建失败:', e)
        this.messages.push({ role: 'system', content: '新建对话失败: ' + (e.message || e) })
      }
    },

    async removeSession(sessionId) {
      if (this.busy) return
      const label = (this.sessions.find((s) => s.session_id === sessionId) || {}).title || '这条对话'
      if (!confirm(`删除「${label}」?\n\n对话内容会一起删掉,不可恢复。`)) return

      try {
        await sessionApi.remove(sessionId)
      } catch (e) {
        // 404 = 库里本来就没有（比如刚新建还没说话就删），当成已删除
        if (e.status !== 404) {
          this.messages.push({ role: 'system', content: '删除失败: ' + (e.message || e) })
          return
        }
      }

      this.listVersion++
      this.sessionsLoading = false
      const wasActive = sessionId === this.activeSessionId
      const remaining = this.sessions.filter((s) => s.session_id !== sessionId)
      this.sessions = remaining
      if (!wasActive) return
      // 删掉的正是当前这条：挪到剩下的第一条，一条都没了就开新的
      if (remaining.length) await this.selectSession(remaining[0].session_id)
      else await this.createSession()
    },
  },
}
</script>

<style>
.app-container {
  display: flex;
  flex-direction: column;
  height: 100vh;
  max-width: 1440px;
  margin: 0 auto;
  padding: 12px 20px 16px;
}
.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 4px 14px;
}
.brand {
  display: flex;
  align-items: center;
  gap: 10px;
}
.brand-mark {
  width: 36px;
  height: 36px;
  border-radius: 10px;
  background: linear-gradient(135deg, #6366f1, #4f46e5);
  color: #fff;
  font-size: 12.5px;
  font-weight: 700;
  letter-spacing: 0.4px;
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: var(--shadow-sm);
}
.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.3;
}
.header h1 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: var(--text);
}
.brand-sub {
  font-size: 12px;
  color: var(--text-3);
}
.status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 11px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  background: var(--danger-soft);
  color: var(--danger);
}
.status .dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
}
.status.connected {
  background: var(--success-soft);
  color: var(--success);
}
/* min-height:0 让 flex 子项能收缩——否则内容撑开父级，内部 overflow 不生效 */
.main-content {
  display: flex;
  gap: 16px;
  flex: 1;
  min-height: 0;
}
.sidebar {
  width: 340px;
  flex-shrink: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
/* 7 个标签排 4 列固定网格，第二行会空一格很难看；
   改成 flex 自动换行 + flex-grow，后面一行 3 个自己撑满整行。 */
.sidebar-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin: 12px 12px 6px;
  padding: 4px;
  background: var(--surface-2);
  border-radius: var(--radius);
}
.sidebar-tabs button {
  flex: 1 1 calc(25% - 4px);
  min-width: 72px;
  padding: 7px 2px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--text-2);
  font-size: 11px;
  white-space: nowrap;
  transition: background 0.15s, color 0.15s, box-shadow 0.15s;
}
.sidebar-tabs button:hover {
  background: rgba(255, 255, 255, 0.75);
  color: var(--text);
}
.sidebar-tabs button.active {
  background: var(--surface);
  color: var(--primary);
  font-weight: 600;
  box-shadow: var(--shadow-sm);
}
.sidebar-content {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 8px 14px 14px;
}
.mobile-nav { display: none; }
@media (max-width: 850px) {
  .app-container { height: 100dvh; padding: 6px 8px 8px; }
  .header { padding: 4px 4px 10px; }
  .mobile-nav {
    display: grid; place-items: center; width: 36px; height: 36px;
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 10px; color: var(--text);
  }
  .brand-sub { display: none; }
  .sidebar { display: none; width: 100%; }
  .menu-open .sidebar { display: flex; }
  .menu-open .chat-area { display: none; }
}
@media (max-width: 355px) { .brand-mark { display: none; } }
</style>
