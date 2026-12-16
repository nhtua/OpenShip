<script setup lang="ts">
import type { ChatMessage } from '@/types'
import { Icon } from '@/components/ui'
import { formatFileSize } from '@/lib/uploadFiles'
import MarkdownContent from './MarkdownContent.vue'

defineProps<{
  message: ChatMessage
}>()

const emit = defineEmits<{
  'select-attachment': [artifactId: string]
}>()
</script>

<template>
  <!-- Right-aligned user bubble, semantic primary tint (plan Task 6.6). -->
  <div class="message flex min-w-0 justify-end" data-testid="bubble-user">
    <div
      class="min-w-0 max-w-full rounded-lg border border-primary/30 bg-primary/15 px-4 py-3 md:max-w-2xl"
    >
      <div
        v-if="message.attachments?.length"
        class="mb-2 flex flex-wrap gap-1.5"
        data-testid="message-attachments"
      >
        <template v-for="item in message.attachments" :key="item.id">
          <span
            v-if="item.status === 'deleted' || item.status === 'deleting'"
            data-testid="message-attachment"
            class="inline-flex items-center gap-1.5 rounded-full border border-border bg-background/60 px-2.5 py-1 text-xs text-muted-foreground line-through"
          >
            <Icon name="paperclip" aria-hidden="true" />
            <span class="max-w-44 truncate">{{ item.name }}</span>
          </span>
          <button
            v-else
            type="button"
            data-testid="message-attachment"
            :aria-label="`Preview ${item.name}`"
            class="inline-flex items-center gap-1.5 rounded-full border border-primary/30 bg-background/80 px-2.5 py-1 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            @click="emit('select-attachment', item.id)"
          >
            <Icon name="paperclip" aria-hidden="true" class="text-muted-foreground" />
            <span class="max-w-44 truncate font-medium">{{ item.name }}</span>
            <span v-if="item.size_bytes !== undefined" class="text-muted-foreground">
              {{ formatFileSize(item.size_bytes) }}
            </span>
          </button>
        </template>
      </div>
      <MarkdownContent :content="message.content" />
    </div>
  </div>
</template>
