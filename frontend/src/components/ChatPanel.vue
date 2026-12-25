<template>
  <div class="chat-area">
    <div class="messages" ref="messagesContainer">
      <button v-if="hasOlder" class="older" :disabled="busy" @click="$emit('older')">加载更早的消息</button>
      <!-- 空会话占位：没消息时整块白板太冷清，给一句引导 -->
      <div v-if="!rendered.length" class="empty-state">
        <div class="empty-mark">💬</div>
        <div class="empty-title">开始一段新对话</div>
        <div class="empty-sub">直接描述任务，也可以粘贴截图或拖入文件；我会自己拆步骤、调工具再给结果。</div>
      </div>
      <template v-for="(msg, index) in rendered" :key="index">
        <!-- 进度卡片紧贴在「正在流式输出的那条回答」上面：回答一边出，卡片一边留在它上方 -->
        <ActivityTrace v-if="msg.progress" :summary="msg.progress" :duration="msg.elapsed" />
        <ActivityTrace v-else-if="busy && index === traceAnchorIndex" :steps="activity" :started-at="turnStart" busy />
        <div class="message" :class="msg.role">
        <div v-if="msg.html" class="message-content" v-html="msg.html"></div>
        <!--
          用户粘贴的图片:气泡下方一排缩略图。
          图片走的是**多模态通道**(直接进 LLM 的 image_url),不走【已上传文件】文本块。
        -->
        <div v-if="msg.images && msg.images.length" class="message-images">
          <a
            v-for="im in msg.images"
            :key="im.path"
            class="msg-image"
            :href="imageUrl(im)"
            target="_blank"
            rel="noopener"
            :title="im.name"
          >
            <img :src="imageUrl(im)" :alt="im.name" />
          </a>
        </div>
        <!--
          用户上传的文件:气泡下方一行 chip。
          正文里的「【已上传文件】」段被 parseMessage 拆出来了 ——
          那段是给 Agent 看的路径清单，直接摊在气泡里又长又难看。
        -->
        <div v-if="msg.files.length" class="message-files">
          <div v-for="f in msg.files" :key="f.path" class="msg-file" :title="f.path">
            <span class="attach-icon">{{ fileIcon(f.name) }}</span>
            <span class="msg-file-name">{{ f.name }}</span>
          </div>
        </div>
        <!--
          产物下载:python_exec / write_script 生成的文件(报表、图片、视频…)。
          以前只落在后端工作区里,用户完全看不到。
        -->
        <div v-if="msg.artifacts && msg.artifacts.length" class="artifact-list">
          <div class="artifact-title">📎 生成的文件</div>
          <div v-for="a in msg.artifacts" :key="a.path" class="artifact-row">
            <a
              class="artifact-link"
              :href="artifactUrl(a)"
              target="_blank"
              rel="noopener"
              :title="a.path"
            >{{ a.name }}</a>
            <span class="artifact-size">{{ formatSize(a.size) }}</span>
            <a class="artifact-dl" :href="artifactUrl(a, true)" :download="a.name" title="下载">⬇</a>
          </div>
        </div>
        <div
          v-if="msg.clarification && msg.clarification.options && msg.clarification.options.length"
          class="clarify-options"
        >
          <button
            v-for="opt in msg.clarification.options"
            :key="opt"
            class="clarify-chip"
            :disabled="!connected"
            @click="sendMessage(opt)"
          >{{ opt }}</button>
        </div>
        <!-- 结构化决策卡:重大决策需用户拍板，推荐项仅高亮不自动执行 -->
        <div
          v-if="msg.decision && msg.decision.options && msg.decision.options.length"
          class="decision-card"
          :class="{ 'decision-major': msg.decision.risk === 'major', 'decision-done': msg.decision.resolved }"
        >
          <div class="decision-head">
            <span class="decision-badge">
              {{ msg.decision.risk === 'major' ? '重大决策 · 需你确认' : '请选择方案' }}
            </span>
            <span v-if="msg.decision.resolved" class="decision-picked">
              已选择：{{ msg.decision.resolvedLabel }}
            </span>
          </div>
          <div class="decision-question">{{ msg.decision.question }}</div>
          <div class="decision-options">
            <button
              v-for="opt in msg.decision.options"
              :key="opt.id"
              class="decision-opt"
              :class="{ recommended: opt.recommended }"
              :disabled="!connected || msg.decision.resolved"
              @click="chooseDecision(msg.decision, opt)"
            >
              <div class="decision-opt-title">
                <span>{{ opt.label }}</span>
                <span v-if="opt.recommended" class="decision-rec">推荐</span>
              </div>
              <div v-if="opt.description" class="decision-opt-desc">{{ opt.description }}</div>
              <div v-if="opt.consequence" class="decision-opt-consequence">影响：{{ opt.consequence }}</div>
            </button>
          </div>
          <div v-if="!msg.decision.resolved" class="decision-custom">
            <input
              v-model="customDecision[msg.decision.decision_id]"
              class="decision-custom-input"
              type="text"
              placeholder="我有别的想法，直接输入…"
              :disabled="!connected"
              @keyup.enter="submitCustomDecision(msg.decision)"
            />
            <button
              class="decision-custom-btn"
              :disabled="!connected || !customDecision[msg.decision.decision_id]"
              @click="submitCustomDecision(msg.decision)"
            >按我的想法继续</button>
          </div>
        </div>
        <!--
          回答反馈:「👍 / 👎」是自演化最可靠的质量信号。
          关联靠 message_final 事件带的 execution_id。
        -->
        <TokenUsage v-if="msg.usage" :usage="msg.usage" />
        <div v-if="msg.role === 'assistant' && msg.execution_id" class="feedback-row">
          <button
            class="fb-btn"
            :class="{ active: msg.feedback === true }"
            :disabled="!connected"
            title="这个回答是对的"
            @click="sendFeedback(msg, true)"
          >👍</button>
          <button
            class="fb-btn"
            :class="{ active: msg.feedback === false }"
            :disabled="!connected"
            title="这个回答不对,记下来让系统改"
            @click="sendFeedback(msg, false)"
          >👎</button>
          <span v-if="msg.feedback !== undefined && msg.feedback !== null" class="fb-done">
            {{ msg.feedback ? '已标记为正确' : '已记为错误,系统会学习' }}
          </span>
        </div>
        </div>
      </template>
      <!-- 最后一条还是用户气泡（规划中、工具还在跑）→ 卡片贴在列表末尾 -->
      <ActivityTrace v-if="busy && traceAnchorIndex < 0" :steps="activity" :started-at="turnStart" busy />
    </div>
    <div
      class="composer"
      :class="{ dragging }"
      @dragover.prevent="onDragOver"
      @dragleave.prevent="onDragLeave"
      @drop.prevent="onDrop"
    >
      <!-- 待发送的附件。上传是**选完立刻传**，不是等点发送才传：
           早传早报错（格式不支持 / 超限），不用等到 agent 那边才炸。 -->
      <div v-if="attachments.length || uploading || uploadError" class="attach-tray">
        <div v-for="(a, i) in attachments" :key="a.path" class="attach-chip">
          <img v-if="a.kind === 'image' && a.url" class="attach-thumb" :src="imageUrl(a)" :alt="a.name" />
          <span v-else class="attach-icon">{{ fileIcon(a.name) }}</span>
          <span class="attach-name" :title="a.path">{{ a.name }}</span>
          <span class="attach-size">{{ formatSize(a.size) }}</span>
          <button class="attach-del" title="移除" @click="removeAttachment(i)">✕</button>
        </div>
        <div v-if="uploading" class="attach-chip attach-pending">
          <span class="attach-icon">⏳</span>上传中…
        </div>
        <div v-if="uploadError" class="attach-error">{{ uploadError }}</div>
        <div v-if="dragging" class="attach-hint">松开即可上传</div>
      </div>

      <div class="input-area">
        <!--
          文档工具（read_document）一直都在，但它吃的是后端磁盘上的路径。
          浏览器里的 File 对象对后端完全不可见 —— 没有这个入口，
          "能读 PDF / docx" 就等于没有。
        -->
        <button
          class="attach-btn"
          :disabled="!connected || uploading"
          :title="`上传文件（${ACCEPT_HINT}）`"
          @click="pickFiles"
        >📎</button>
        <input
          ref="fileInput"
          type="file"
          multiple
          hidden
          :accept="ACCEPT"
          @change="onFilesPicked"
        />
        <input
          v-model="inputMessage"
          @keyup.enter="sendMessage"
          @paste="onPaste"
          :placeholder="attachments.length ? '说说要拿这些文件做什么…' : '输入任务...（可直接粘贴截图）'"
          :disabled="!connected"
        />
        <button v-if="busy" :disabled="!connected" @click="$emit('cancel')">停止生成</button>
        <button v-else @click="sendMessage" :disabled="!connected || (!inputMessage.trim() && !attachments.length)">发送</button>
        <!--
          「新对话」= 真的开一条新会话（左侧列表里会多一条），不是清空当前这条。
          以前这个位置是 ↺「重置」，做的是"同一个会话里让模型忘掉上文"——
          用户在列表里看不到任何变化，自然就问"新对话在哪儿建"。
          回答还在流的时候禁掉：切走会让上一条回答的增量飘进新会话。
        -->
        <button
          @click="$emit('new-session')"
          class="reset-btn"
          :disabled="busy"
          :title="busy ? '正在生成回答，等它说完再开新对话' : '新对话（当前这条会留在左侧列表里）'"
        >＋</button>
      </div>
    </div>
  </div>
</template>

<script>
import MarkdownIt from 'markdown-it'
import { apiUrl, uploadApi } from '../api/client'
import { wsService } from '../websocket'
import ActivityTrace from './ActivityTrace.vue'
import TokenUsage from './TokenUsage.vue'

//: 可上传的扩展名 —— 文档部分必须与后端 tools/document.py 的 SUPPORTED_SUFFIXES 对齐。
//: 多写一个只是让文件选择框更宽松，服务端仍会拒；少写一个用户就选不到。
//: 图片部分必须与后端 backend/main.py 的 IMAGE_SUFFIXES 对齐 ——
//: 图片走的是多模态通道（直接进 LLM），不是 read_document。
const ACCEPT = [
  '.docx', '.xlsx', '.xlsm', '.pptx', '.pdf',
  '.md', '.markdown', '.txt', '.csv', '.html', '.htm', '.json', '.xml', '.log',
  '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp',
].join(',')

const ACCEPT_HINT = 'pdf / docx / xlsx / pptx / md / txt / csv… / 图片'

//: 粘贴图片时浏览器给的 MIME → 落盘扩展名。
//: 剪贴板里的图片常常只有 MIME 没有文件名（"image.png"），后端按扩展名判类型，
//: 这里必须自己补一个扩展名，否则上传会被当"无扩展名"拒掉。
const MIME_EXT = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/gif': 'gif',
  'image/webp': 'webp',
  'image/bmp': 'bmp',
}

//: 单轮最多带几张图（与后端 core/image_payload.py 的 MAX_IMAGES_PER_TURN 对齐）。
const MAX_IMAGES = 4

//: 附件清单在消息正文里的分节标记。
//:
//: 用纯文本而不是 WS 协议字段，是因为这份清单**必须跟消息一起被存下来** ——
//: 否则下次打开这条会话，用户看到"帮我总结这个文档"却不知道说的是哪个文件。
//: 代价是正文里多一段路径（渲染时由 parseMessage 拆出来变成 chip）。
const ATTACH_HEADER = '【已上传文件】'

const FILE_ICONS = {
  pdf: '📕', docx: '📄', xlsx: '📊', xlsm: '📊', pptx: '📽',
  md: '📝', markdown: '📝', txt: '📄', csv: '📊',
  json: '🧾', xml: '🧾', html: '🌐', htm: '🌐', log: '📄',
  png: '🖼', jpg: '🖼', jpeg: '🖼', gif: '🖼', webp: '🖼', bmp: '🖼',
}

//: markdown 渲染结果缓存（模块级，不进响应式）。
//:
//: 流式输出时 messages 每个 delta 都会变，computed 重算就会把**所有**历史消息
//: 重新 render 一遍。历史消息的 content 从不变化，缓存命中率很高；
//: 真正在变的只有最后一条。不缓存的话长会话流式输出会明显卡。
const HTML_CACHE = new Map()
const HTML_CACHE_MAX = 300

export default {
  name: 'ChatPanel',
  components: { ActivityTrace, TokenUsage },
  props: {
    connected: Boolean,
    messages: Array,
    hasOlder: Boolean,
    /** 有一轮回答正在流式输出 */
    busy: Boolean,
    turnStart: Number,
    /**
     * 本轮（或刚结束的那一轮）的步骤流：`[{ event, payload }]`。
     *
     * 由 App.vue 从流转事件收集后传下来，只在对话里展示「agent 现在在做什么」；
     * 完整明细仍然在左侧「流转」标签里。
     */
    activity: { type: Array, default: () => [] },
    /** 当前会话 id —— 上传按会话分目录，将来删会话能整批清掉 */
    sessionId: { type: String, default: '' },
  },
  emits: ['older', 'send', 'cancel', 'decision', 'new-session', 'feedback'],
  data() {
    return {
      inputMessage: '',
      /** 每张决策卡的自定义意见草稿（按 decision_id 隔离） */
      customDecision: {},
      md: new MarkdownIt({ html: false, linkify: true, typographer: true, breaks: true }),
      /** 已上传、等着随下一条消息发出去的附件 */
      attachments: [],
      uploading: false,
      uploadError: '',
      dragging: false,
      ACCEPT,
      ACCEPT_HINT,
    }
  },
  computed: {
    /**
     * 把每条消息拆成「正文 HTML + 附件 chips」。
     *
     * 放在 computed 而不是模板里调方法：v-for 每帧都会重渲染，
     * 在里面反复 markdown 渲染历史消息是纯浪费（长会话肉眼可见地卡）。
     */
    rendered() {
      return (this.messages || []).map((m) => {
        const parsed = this.parseMessage(m.content || '')
        return {
          ...m,
          html: this.renderMarkdown(parsed.text),
          files: parsed.files,
        }
      })
    },
    /**
     * 卡片插在哪：最后一条是助手回答时，插在它前面（贴着答案上方）；
     * 返回 -1 表示最后一条不是助手（还在规划/调工具），卡片贴列表末尾。
     */
    traceAnchorIndex() {
      const list = this.rendered
      if (!list.length) return -1
      return list[list.length - 1].role === 'assistant' ? list.length - 1 : -1
    },
  },
  watch: {
    messages: {
      deep: true,
      handler(next, prev) {
        const el = this.$refs.messagesContainer
        if (el && prev?.length && next.length > prev.length && next.at(-1) === prev.at(-1)) {
          const offset = el.scrollHeight - el.scrollTop
          this.$nextTick(() => { el.scrollTop = el.scrollHeight - offset })
        } else this.$nextTick(this.scrollToBottom)
      },
    },
    /** 步骤流每来一条就把视口带回底部 —— 否则新进度被挡在屏幕外 */
    activity: {
      deep: true,
      handler() { this.$nextTick(this.scrollToBottom) },
    },
    /**
     * 换会话就丢掉待发送的附件。
     *
     * 附件是挂在**一条会话**上的（上传目录按 session 分），切走之后还留着，
     * 下一个会话发出去就会带着上一条会话的文件 —— 路径虽然还有效，
     * 但语义上完全是错的（用户以为传给了新会话）。
     */
    sessionId() {
      this.attachments = []
      this.uploadError = ''
    },
  },
  methods: {
    renderMarkdown(content) {
      if (!content) return ''
      const cached = HTML_CACHE.get(content)
      if (cached !== undefined) return cached
      const html = this.md.render(content)
      // 简单的封顶：聊天内容本身不重复，超出就整个丢掉重建
      if (HTML_CACHE.size >= HTML_CACHE_MAX) HTML_CACHE.clear()
      HTML_CACHE.set(content, html)
      return html
    },

    // ===== 附件 =====

    fileIcon(name) {
      const ext = String(name || '').split('.').pop().toLowerCase()
      return FILE_ICONS[ext] || '📎'
    },

    /**
     * 把正文尾部的【已上传文件】段拆出来。
     *
     * 用 `lastIndexOf`：附件段永远在末尾，而用户正文里万一手打了这几个字
     * （比如贴一段日志），也不会被误当成分节标记。
     */
    parseMessage(content) {
      const idx = content.lastIndexOf(ATTACH_HEADER)
      if (idx < 0) return { text: content, files: [] }

      const files = []
      for (const line of content.slice(idx).split('\n')) {
        // 格式：`- 报告.docx → D:\...\uploads\s-xxx\ab12_报告.docx`
        const m = line.match(/^-\s+(.+?)\s*→\s*(.+)$/)
        if (m) files.push({ name: m[1].trim(), path: m[2].trim() })
      }
      return { text: content.slice(0, idx).trim(), files }
    },

    /** 用户正文 + 附件清单 —— 这就是真正发给后端的 content */
    composeContent(text, files) {
      if (!files.length) return text
      const lines = files.map((f) => `- ${f.name} → ${f.path}`)
      const block = [ATTACH_HEADER, ...lines].join('\n')
      return text ? `${text}\n\n${block}` : block
    },

    pickFiles() {
      const el = this.$refs.fileInput
      if (el) el.click()
    },

    onFilesPicked(event) {
      const files = Array.from(event.target.files || [])
      // 清空 value，否则连选两次同一个文件不会触发 change
      event.target.value = ''
      this.uploadFiles(files)
    },

    /**
     * 逐个上传。串行而不是 Promise.all：一次拖二十个文件时，
     * 并发上传只会让进度看起来更乱，也让后端的 30MB 校验更难给出准确提示。
     */
    async uploadFiles(files) {
      if (!files.length) return
      this.dragging = false
      this.uploadError = ''

      for (const file of files) {
        this.uploading = true
        try {
          const info = await uploadApi.send(file, this.sessionId)
          if (info.kind !== 'image' && !info.readable) {
            // 能存但读不了（改了后缀的旧 .doc 之类）。这种文件附上去只会让
            // agent 白跑一次 read_document 再报错，直接挡在这一步。
            this.uploadError = `${info.name}：${info.hint || '这个格式读不了'}`
            continue
          }
          this.attachments.push({
            name: info.name,
            path: info.path,
            size: info.size,
            format: info.format,
            // 图片与文档是两条完全不同的通道：图片走多模态，文档走路径清单
            kind: info.kind === 'image' ? 'image' : 'document',
            mime: info.mime || '',
            url: info.url || '',
          })
        } catch (err) {
          this.uploadError = `${file.name}：${err.message || err}`
        } finally {
          this.uploading = false
        }
      }
    },

    /**
     * 粘贴图片（截图、复制网页图片、QQ/微信截图…）。
     *
     * 剪贴板里的图片是 `clipboardData.items` 里的 image 项，不是文件项 ——
     * 没有文件名，也没有扩展名，所以要先自己造一个带扩展名的 File，
     * 否则后端按扩展名判类型时会当成"无扩展名"拒掉。
     */
    onPaste(event) {
      if (!this.connected || this.uploading) return
      const items = (event.clipboardData && event.clipboardData.items) || []
      const files = []
      for (const item of items) {
        if (!item.type || !item.type.startsWith('image/')) continue
        const file = item.getAsFile && item.getAsFile()
        if (!file) continue
        files.push(this._renamePasted(file))
      }
      if (!files.length) return
      // 只有"纯图片"才拦下默认粘贴：剪贴板里同时有文字时（比如从网页复制
      // 带文字的图），文字还得照常贴进去，不能被吞掉。
      const text = (event.clipboardData && event.clipboardData.getData('text/plain')) || ''
      if (!text.trim()) event.preventDefault()
      this.uploadFiles(files)
    },

    /** 给剪贴板图片补一个带扩展名的文件名 */
    _renamePasted(file) {
      const ext = MIME_EXT[file.type] || 'png'
      const name = `paste-${Date.now()}.${ext}`
      try {
        return new File([file], name, { type: file.type })
      } catch (e) {
        // 老浏览器没有 File 构造器 —— 退回原 File（多半没有扩展名，会被后端拒）
        return file
      }
    },

    removeAttachment(index) {
      this.attachments.splice(index, 1)
      if (!this.attachments.length) this.uploadError = ''
    },

    onDragOver() {
      if (this.connected && !this.uploading) this.dragging = true
    },

    onDragLeave(event) {
      // 拖过子元素也会触发 dragleave，只认真正离开整个 composer 的那次
      if (event.currentTarget && event.relatedTarget
        && event.currentTarget.contains(event.relatedTarget)) return
      this.dragging = false
    },

    onDrop(event) {
      this.dragging = false
      if (!this.connected || this.uploading) return
      const files = Array.from((event.dataTransfer && event.dataTransfer.files) || [])
      this.uploadFiles(files)
    },

    // ===== 往返 =====

    // 产物链接（本地单用户，无令牌）
    artifactUrl(artifact, download = false) {
      const base = artifact.url || `/api/artifacts/${artifact.path}`
      // 后端偶尔返回绝对地址（外部产物），直接用，不要再拼 base
      if (/^https?:\/\//i.test(base)) return base
      return apiUrl(base, download ? { download: true } : {})
    },

    /** 上传图片的预览地址（后端上传接口随路径一起给回来的） */
    imageUrl(image) {
      const base = (image && image.url) || ''
      if (!base) return ''
      if (/^https?:\/\//i.test(base)) return base
      return apiUrl(base)
    },

    formatSize(bytes) {
      const n = Number(bytes) || 0
      if (n < 1024) return `${n} B`
      if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
      return `${(n / 1024 / 1024).toFixed(1)} MB`
    },
    // sendMessage(prefill):prefill 是候选项文本(来自澄清按钮);
    // 回车触发时 prefill 是 KeyboardEvent,此时用输入框内容
    sendMessage(prefill) {
      const raw = typeof prefill === 'string' ? prefill : this.inputMessage
      const msg = raw.trim()
      const files = this.attachments
      // 只传文件不写字也允许发 —— "帮我看看"这种话本来就可以省
      if (this.busy || (!msg && !files.length) || !this.connected || this.uploading) return
      // 图片与文档是两条完全不同的通道：
      //   文档 → 正文里的【已上传文件】路径清单（规划器看到路径就能调 read_document）
      //   图片 → messages.images（多模态，直接以 image_url 进 LLM）
      const docs = files.filter((a) => a.kind !== 'image')
      const images = files
        .filter((a) => a.kind === 'image')
        .slice(0, MAX_IMAGES)
        .map((a) => ({ path: a.path, name: a.name, mime: a.mime || '', url: a.url || '' }))
      this.$emit('send', this.composeContent(msg, docs), images)
      this.inputMessage = ''
      this.attachments = []
      this.uploadError = ''
    },
    // 决策卡点选：把 option_id 一并带回，避免靠文本猜
    chooseDecision(decision, opt) {
      if (!decision || !opt || decision.resolved) return
      decision.resolved = true
      decision.resolvedLabel = opt.label
      this.$emit('decision', {
        decision_id: decision.decision_id,
        option_id: opt.id,
        label: opt.label,
      })
    },
    // 决策卡自定义意见：与点选等价，用户永远可以提出自己的想法
    submitCustomDecision(decision) {
      if (!decision || decision.resolved) return
      const text = String(this.customDecision[decision.decision_id] || '').trim()
      if (!text) return
      decision.resolved = true
      decision.resolvedLabel = text
      this.$emit('decision', {
        decision_id: decision.decision_id,
        option_id: '',
        label: text,
      })
      this.customDecision[decision.decision_id] = ''
    },
    // 回答反馈:👍 / 👎
    sendFeedback(msg, accepted) {
      if (!msg || !msg.execution_id) return
      this.$emit('feedback', {
        execution_id: msg.execution_id,
        accepted,
        comment: accepted ? '' : '用户标记该回答不正确',
      })
    },
    scrollToBottom() {
      const c = this.$refs.messagesContainer
      if (c) c.scrollTop = c.scrollHeight
    },
  },
}
</script>

<style scoped>
.chat-area {
  display: flex;
  flex-direction: column;
  flex: 1;
  /* 纵向 flex 子项默认 min-height:auto(=内容高度)，不会收缩。
     不加这行，.messages 的 overflow-y:auto 永远不生效。 */
  min-height: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
  overflow: hidden;
}
.messages {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 28px 28px 8px;
}
.empty-state {
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 0 24px 32px;
  text-align: center;
  user-select: none;
}
.empty-mark {
  width: 48px;
  height: 48px;
  border-radius: 14px;
  background: var(--primary-soft);
  border: 1px solid var(--primary-border);
  color: var(--primary);
  font-size: 22px;
  line-height: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  margin-bottom: 6px;
}
.empty-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text);
}
.empty-sub {
  max-width: 360px;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-3);
}
.message {
  width: 100%;
  max-width: 860px;
  margin: 0 auto 18px;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
}
.message.user {
  align-items: flex-end;
}
.message.assistant,
.message.system {
  align-items: flex-start;
}
.message-content {
  max-width: 82%;
  padding: 12px 16px;
  border-radius: 14px;
  line-height: 1.65;
  font-size: 14px;
  word-break: break-word;
}
.message.user .message-content {
  background: var(--primary);
  color: #fff;
  border-bottom-right-radius: 4px;
  box-shadow: 0 1px 2px rgba(79, 70, 229, 0.25);
}
.message.assistant .message-content {
  max-width: 100%;
  background: var(--surface-2);
  color: var(--text);
  border: 1px solid var(--border);
  border-top-left-radius: 4px;
}
.message.system .message-content {
  background: var(--warn-soft);
  color: var(--warn);
  border: 1px solid #fde68a;
  font-size: 12.5px;
}

/* ===== Markdown 渲染（v-html 内容） ===== */
.message-content :deep(p) {
  margin: 0 0 8px;
}
.message-content :deep(p:last-child) {
  margin-bottom: 0;
}
.message-content :deep(h1),
.message-content :deep(h2),
.message-content :deep(h3),
.message-content :deep(h4) {
  margin: 16px 0 8px;
  font-weight: 600;
  line-height: 1.35;
}
.message-content :deep(h1) { font-size: 18px; }
.message-content :deep(h2) { font-size: 16px; }
.message-content :deep(h3),
.message-content :deep(h4) { font-size: 14.5px; }
.message-content :deep(ul),
.message-content :deep(ol) {
  margin: 6px 0 10px;
  padding-left: 22px;
}
.message-content :deep(li) {
  margin: 3px 0;
}
.message-content :deep(code) {
  font-family: var(--mono);
  font-size: 12.5px;
  background: var(--surface-3);
  padding: 1.5px 5px;
  border-radius: 5px;
}
.message.user .message-content :deep(code) {
  background: rgba(255, 255, 255, 0.22);
}
.message-content :deep(pre) {
  margin: 10px 0;
  padding: 12px 14px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  overflow-x: auto;
}
.message-content :deep(pre code) {
  background: none;
  padding: 0;
  font-size: 12.5px;
  line-height: 1.6;
}
.message-content :deep(blockquote) {
  margin: 10px 0;
  padding: 6px 12px;
  border-left: 3px solid var(--primary-border);
  background: var(--surface);
  color: var(--text-2);
  border-radius: 0 8px 8px 0;
}
.message-content :deep(table) {
  border-collapse: collapse;
  margin: 10px 0;
  font-size: 13px;
  display: block;
  overflow-x: auto;
}
.message-content :deep(th),
.message-content :deep(td) {
  border: 1px solid var(--border);
  padding: 6px 10px;
}
.message-content :deep(th) {
  background: var(--surface-3);
  font-weight: 600;
}
.message-content :deep(a) {
  color: var(--primary);
}
.message.user .message-content :deep(a) {
  color: #fff;
  text-decoration: underline;
}
.message-content :deep(hr) {
  border: none;
  border-top: 1px solid var(--border);
  margin: 14px 0;
}
.message-content :deep(img) {
  max-width: 100%;
  border-radius: 8px;
}

/* 澄清候选项:点一下就当用户回答了 */
.clarify-options {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 2px;
  max-width: 82%;
}
.clarify-chip {
  padding: 6px 13px;
  border-radius: 999px;
  border: 1px solid var(--primary-border);
  background: var(--primary-soft);
  color: var(--primary);
  font-size: 12.5px;
  cursor: pointer;
  transition: background 0.15s, border-color 0.15s, color 0.15s;
}
.clarify-chip:hover:not(:disabled) {
  background: var(--primary);
  border-color: var(--primary);
  color: #fff;
}
.clarify-chip:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

/* 结构化决策卡（docs/46） */
.decision-card {
  margin-top: 8px;
  padding: 12px 14px;
  border: 1px solid var(--primary-border);
  border-radius: var(--radius);
  background: var(--surface-2);
  max-width: 92%;
}
.decision-major {
  border-color: var(--danger);
  background: var(--danger-soft);
}
.decision-done {
  opacity: 0.65;
}
.decision-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.decision-badge {
  font-size: 11.5px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--primary-soft);
  color: var(--primary);
}
.decision-major .decision-badge {
  background: var(--danger);
  color: #fff;
}
.decision-picked {
  font-size: 12px;
  color: var(--success);
}
.decision-question {
  margin: 8px 0 10px;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text);
}
.decision-options {
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.decision-opt {
  text-align: left;
  padding: 9px 11px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--text);
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s;
}
.decision-opt:hover:not(:disabled) {
  border-color: var(--primary);
  background: var(--primary-soft);
}
.decision-opt.recommended {
  border-color: var(--primary);
  box-shadow: inset 3px 0 0 var(--primary);
}
.decision-opt:disabled {
  cursor: default;
  opacity: 0.75;
}
.decision-opt-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  font-weight: 600;
}
.decision-rec {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--primary-soft);
  color: var(--primary);
}
.decision-opt-desc {
  margin-top: 3px;
  font-size: 12px;
  color: var(--text-2);
}
.decision-opt-consequence {
  margin-top: 2px;
  font-size: 11.5px;
  color: var(--warn);
}
.decision-custom {
  display: flex;
  gap: 6px;
  margin-top: 9px;
}
.decision-custom-input {
  flex: 1;
  min-width: 0;
  padding: 6px 10px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--text);
  font-size: 12.5px;
}
.decision-custom-btn {
  padding: 6px 11px;
  border: 1px solid var(--primary-border);
  border-radius: var(--radius-sm);
  background: var(--primary-soft);
  color: var(--primary);
  font-size: 12.5px;
  cursor: pointer;
  white-space: nowrap;
}
.decision-custom-btn:hover:not(:disabled) {
  background: var(--primary);
  border-color: var(--primary);
  color: #fff;
}
.decision-custom-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
/* 回答反馈按钮:自演化的质量信号入口 */
.feedback-row {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 2px;
  margin-left: 2px;
}
.fb-btn {
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--surface);
  cursor: pointer;
  font-size: 13px;
  line-height: 1.5;
  opacity: 0.7;
  transition: opacity 0.15s, background 0.15s, border-color 0.15s;
}
.fb-btn:hover:not(:disabled) {
  opacity: 1;
  background: var(--surface-2);
  border-color: var(--border-strong);
}
.fb-btn.active {
  opacity: 1;
  border-color: var(--primary-border);
  background: var(--primary-soft);
}
.fb-btn:disabled {
  cursor: not-allowed;
}
.fb-done {
  font-size: 11px;
  color: var(--text-3);
}
/* 产物下载 */
.artifact-list {
  max-width: 82%;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 10px 12px;
}
.artifact-title {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-2);
  margin-bottom: 6px;
}
.artifact-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 4px 0;
  font-size: 12.5px;
}
.artifact-link {
  color: var(--primary);
  font-weight: 500;
  text-decoration: none;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.artifact-link:hover {
  text-decoration: underline;
}
.artifact-size {
  color: var(--text-3);
  font-size: 11.5px;
  flex-shrink: 0;
}
.artifact-dl {
  margin-left: auto;
  color: var(--text-2);
  text-decoration: none;
  padding: 0 4px;
  flex-shrink: 0;
}
.artifact-dl:hover {
  color: var(--primary);
}
/* 用户粘贴的图片（气泡下方一排缩略图） */
.message-images {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 2px;
  max-width: 82%;
}
.msg-image {
  display: inline-block;
  line-height: 0;
  border-radius: 10px;
  overflow: hidden;
  border: 1px solid var(--border);
  background: var(--surface-2);
}
.msg-image img {
  width: 120px;
  height: 120px;
  object-fit: cover;
  display: block;
}
/* 附件托盘里的图片缩略图 */
.attach-thumb {
  width: 22px;
  height: 22px;
  object-fit: cover;
  border-radius: 4px;
  flex-shrink: 0;
}
/* 上传的附件（气泡下方一行 chip） */
.message-files {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 2px;
  max-width: 82%;
}
.msg-file {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 260px;
  padding: 4px 9px;
  border-radius: 8px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  font-size: 12px;
  color: var(--text-2);
}
.msg-file-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.attach-icon {
  flex-shrink: 0;
}

/* ===== 输入区 ===== */
.composer {
  border-top: 1px solid var(--border);
  background: var(--surface);
  transition: background 0.15s, box-shadow 0.15s;
}
/* 拖着文件悬停时给整条输入区一个明确的落点 */
.composer.dragging {
  background: var(--primary-soft);
  box-shadow: inset 0 0 0 2px var(--primary-border);
}
.attach-tray {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 12px 16px 0;
}
.attach-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 300px;
  padding: 4px 9px;
  border-radius: 8px;
  background: var(--primary-soft);
  border: 1px solid var(--primary-border);
  font-size: 12px;
  color: var(--primary);
}
.attach-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.attach-size {
  flex-shrink: 0;
  color: var(--text-3);
}
.attach-del {
  padding: 0 3px;
  border: none;
  background: none;
  color: inherit;
  font-size: 11px;
  opacity: 0.65;
  cursor: pointer;
  border-radius: 4px;
}
.attach-del:hover {
  opacity: 1;
}
.attach-pending {
  background: var(--surface-2);
  border-color: var(--border);
  color: var(--text-2);
}
/* 错误要占一整行 —— 文件名 + 原因往往比按钮还长 */
.attach-error {
  width: 100%;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--danger);
}
.attach-hint {
  width: 100%;
  font-size: 12px;
  color: var(--primary);
}
.input-area {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 16px 14px;
}
.input-area input {
  flex: 1;
  padding: 11px 14px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--surface-2);
  color: var(--text);
  font-size: 14px;
  outline: none;
  transition: border-color 0.15s, background 0.15s, box-shadow 0.15s;
}
.input-area input::placeholder {
  color: var(--text-3);
}
.input-area input:focus {
  background: var(--surface);
  border-color: var(--primary-border);
  box-shadow: 0 0 0 3px rgba(79, 70, 229, 0.12);
}
.input-area input:disabled {
  opacity: 0.6;
}
.older {
  display: block;
  margin: 8px auto;
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
  text-decoration: underline;
}
.input-area button {
  padding: 11px 18px;
  border-radius: 10px;
  border: 1px solid transparent;
  background: var(--primary);
  color: #fff;
  font-size: 13.5px;
  font-weight: 500;
  transition: background 0.15s, border-color 0.15s;
}
.input-area button:hover:not(:disabled) {
  background: var(--primary-hover);
}
.input-area button:disabled {
  opacity: 0.45;
}
/* 📎 是次要动作，不该跟「发送」抢视觉重量 */
.input-area .attach-btn {
  padding: 9px 11px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  color: var(--text-2);
  font-size: 15px;
  line-height: 1;
}
.input-area .attach-btn:hover:not(:disabled) {
  background: var(--surface-3);
}
.input-area .reset-btn {
  padding: 11px 14px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  color: var(--text-2);
}
.input-area .reset-btn:hover:not(:disabled) {
  background: var(--surface-3);
}
@media (max-width: 850px) {
  .messages { padding: 16px 12px 6px; }
  .message-content { max-width: 94%; }
  .input-area { padding: 9px 8px; gap: 5px; }
  .input-area input { min-width: 0; font-size: 16px; }
  .input-area button, .input-area .reset-btn, .input-area .attach-btn {
    padding: 10px 9px; white-space: nowrap;
  }
}
</style>
