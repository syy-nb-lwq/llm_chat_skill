<template>
  <div class="tool-list">
    <h4>可用工具</h4>
    <div v-if="tools.length === 0" class="empty">加载中...</div>
    <div v-for="tool in tools" :key="tool.name" class="tool-item">
      <span class="tool-icon">⚙️</span>
      <div class="tool-info">
        <strong>{{ tool.name }}</strong>
        <p>{{ plain(tool.description) }}</p>
      </div>
    </div>
  </div>
</template>

<script>
export default {
  name: 'ToolList',
  props: { tools: { type: Array, default: () => [] } },
  methods: {
    /**
     * 工具描述本来是给模型看的 Markdown，直接摊在卡片里会把 ** 和 ` 当正文显示。
     * 这里只去掉这两种标记，不做完整渲染（描述里极少有列表/链接）。
     */
    plain(text) {
      return String(text || '').replace(/\*\*/g, '').replace(/`/g, '')
    },
  },
}
</script>

<style scoped>
.tool-list h4 {
  margin: 0 0 10px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
}
.empty {
  color: var(--text-3);
  padding: 12px;
  text-align: center;
  font-size: 12.5px;
}
.tool-item {
  display: flex;
  gap: 10px;
  padding: 10px 12px;
  margin-bottom: 8px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius);
}
.tool-icon {
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 15px;
}
.tool-info {
  min-width: 0;
}
.tool-info strong {
  font-size: 13px;
  font-weight: 600;
  display: block;
  color: var(--text);
}
.tool-info p {
  margin: 3px 0 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-2);
}
</style>
