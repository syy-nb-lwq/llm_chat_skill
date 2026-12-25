import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createServer } from 'vite'

const server = await createServer({
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
})
after(() => server.close())
const { default: App } = await server.ssrLoadModule('/src/App.vue')
const { wsService } = await server.ssrLoadModule('/src/websocket.js')
const { sessionApi } = await server.ssrLoadModule('/src/api/client.js')

function view() {
  const vm = { ...App.data(), ...App.methods }
  Object.defineProperty(vm, 'busy', { get: App.computed.busy })
  return vm
}

test('迟到的历史不能覆盖下一条会话', async (t) => {
  const vm = view()
  let resolveOld
  t.mock.method(sessionApi, 'messages', id => id === 'A'
    ? new Promise(resolve => { resolveOld = resolve })
    : Promise.resolve({ messages: [{ role: 'assistant', content: 'B' }] }))
  wsService.session = { session_id: 'A' }
  vm.activeSessionId = 'A'
  const old = vm.loadHistory()
  vm.clearConversation()
  wsService.session = { session_id: 'B' }
  vm.activeSessionId = 'B'
  await vm.loadHistory()
  resolveOld({ messages: [{ role: 'assistant', content: 'A' }] })
  await old
  assert.deepEqual(vm.messages.map(m => m.content), ['B'])
})

test('历史返回前发出的新消息保留，重复发送被拦截', async (t) => {
  const vm = view()
  wsService.session = { session_id: 'A' }
  vm.activeSessionId = 'A'
  vm.isConnected = true
  t.mock.method(sessionApi, 'messages', async () => ({ messages: [{ role: 'user', content: 'old' }] }))
  const chat = t.mock.method(wsService, 'chat', () => {})
  const pending = vm.loadHistory()
  vm.onSend('new')
  vm.onSend('duplicate')
  await pending
  assert.equal(chat.mock.callCount(), 1)
  assert.deepEqual(vm.messages.map(m => m.content), ['new'])
})

test('重连后从数据库恢复完整回答，替换断线前的半条消息', async (t) => {
  const vm = view()
  wsService.session = { session_id: 'A' }
  vm.activeSessionId = 'A'
  vm.messages = [{ role: 'assistant', content: '半条' }]
  t.mock.method(sessionApi, 'messages', async () => ({
    messages: [{ role: 'assistant', content: '完整回答' }],
  }))
  await vm.loadHistory()
  assert.deepEqual(vm.messages.map(m => m.content), ['完整回答'])
})

test('翻页只追加更早的消息，保留最新消息', async (t) => {
  const vm = view()
  wsService.session = { session_id: 'A' }
  vm.activeSessionId = 'A'
  vm.messages = [{ role: 'assistant', content: 'recent' }]
  const fetch = t.mock.method(sessionApi, 'messages', async () => ({
    messages: [{ role: 'user', content: 'earlier' }],
    next_before_seq: null,
  }))
  await vm.loadHistory(30)
  assert.deepEqual(fetch.mock.calls[0].arguments, ['A', 200, 30])
  assert.deepEqual(vm.messages.map(m => m.content), ['earlier', 'recent'])
  assert.equal(vm.historyCursor, null)
})

const { turnProgress } = await server.ssrLoadModule('/src/turnProgress.js')
const { default: Usage } = await server.ssrLoadModule('/src/components/TokenUsage.vue')

test('并行工具回调跟随自己的任务，重试不伪造完成数', () => {
  const vm = view()
  vm.startTurn('demo')
  vm.handlePlan({ tasks: [{}, {}] })
  vm.handleToolCall({ task_id: 'a', tool: 'read_file', params: { private: 'secret' } })
  vm.handleToolCall({ task_id: 'b', tool: 'web_search' })
  vm.handleToolResult({ task_id: 'b', tool: 'web_search' })
  vm.handleThinking({ stage: 'tool_retry', tool: 'read_file', attempt: 2 })
  const running = turnProgress(vm.currentTurn.steps, true)
  assert.equal(running.finished, 1)
  assert.equal(running.planned, 2)
  assert.match(running.title, /第 2 次尝试/)
  vm.handleToolError({ task_id: 'a', tool: 'read_file' })
  vm.addStep('goal_stop', { reason: 'partial' })
  vm.handleMessageDelta({ delta: '部分' })
  vm.handleMessageDelta({ delta: '完成' })
  const usage = { total_tokens: 126, input_tokens: 100, output_tokens: 26, calls: 2, source: 'reported' }
  vm.handleMessageFinal({ content: '部分完成', usage })
  const msg = vm.messages.at(-1)
  assert.deepEqual(msg.usage, usage)
  assert.equal(msg.progress.title, '部分任务已完成')
  assert.equal(msg.progress.failed, 1)
  assert.equal(msg.progress.totalDone, 1)
  assert.equal(vm.turns[0].steps.filter(s => s.event === 'reply_started').length, 1)
  assert.ok(!JSON.stringify(msg.progress).includes('secret'))
})

test('历史恢复保留 token 用量，估算和不完整响应都有标识', async (t) => {
  const vm = view()
  const usage = { total_tokens: 200, estimated_calls: 1, source: 'mixed' }
  t.mock.method(sessionApi, 'messages', async () => ({ messages: [{ role: 'assistant', content: '已完成', usage }] }))
  wsService.session = { session_id: 'stats' }
  vm.activeSessionId = 'stats'
  await vm.loadHistory()
  assert.deepEqual(vm.messages[0].usage, usage)
  assert.equal(Usage.computed.label.call({ usage }), '本轮约')
  assert.equal(Usage.computed.unavailable.call({ usage: { source: 'partial', total_tokens: 0 } }), true)
})

test('等待确认不宣称完成，未保存时保留回答并提示', () => {
  const vm = view()
  vm.startTurn('decision')
  vm.handleMessageDelta({ delta: '请选择' })
  vm.handleDecisionRequest({ decision_id: 'd-1', options: [] })
  vm.handleMessageFinal({ content: '请选择', saved: false })
  assert.match(vm.messages[0].progress.title, /等你选择/)
  assert.equal(vm.messages[0].content, '请选择')
  assert.match(vm.messages[1].content, /未能保存/)
})
