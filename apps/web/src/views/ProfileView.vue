<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Button, Icon } from '@/components/ui'
import AppLayout from '@/layouts/AppLayout.vue'
import { useArtifactsStore } from '@/stores/artifacts'
import { useAuthStore } from '@/stores/auth'
import { useChatStore } from '@/stores/chat'
import { useConnectorsStore } from '@/stores/connectors'
import { useProjectsStore } from '@/stores/projects'

const router = useRouter()
const auth = useAuthStore()
const chat = useChatStore()
const artifacts = useArtifactsStore()
const connectors = useConnectorsStore()
const projects = useProjectsStore()
const projectCreating = ref(false)
const projectCreationError = ref<string | null>(null)

const visibleConversations = computed(() => chat.conversations.filter(
  (conversation) => !conversation.project_id || conversation.project_id === projects.currentProjectId,
))
const busy = computed(() => projects.loading || projectCreating.value)

async function selectProject(projectId: string): Promise<void> {
  if (projectId === projects.currentProjectId || !projects.selectProject(projectId)) return
  projectCreationError.value = null
  const currentConversationProject = chat.currentConversation?.project_id
  if (currentConversationProject && currentConversationProject !== projectId) {
    chat.deselectConversation()
  }
  await connectors.loadProjectContext(projectId)
}

async function createProject(name: string): Promise<void> {
  if (projectCreating.value) return
  projectCreating.value = true
  projectCreationError.value = null
  try {
    const project = await projects.createProject(name)
    await connectors.loadProjectContext(project.id)
  } catch {
    projectCreationError.value = projects.error ?? 'Failed to create project'
  } finally {
    projectCreating.value = false
  }
}

async function createConversation(title: string): Promise<void> {
  const conversation = await chat.createConversation(title, projects.currentProjectId)
  if (conversation) await router.push({ name: 'conversation', params: { conversationId: conversation.id } })
}

async function selectConversation(id: string): Promise<void> {
  await router.push({ name: 'conversation', params: { conversationId: id } })
}

async function signOut(): Promise<void> {
  auth.logout()
  chat.clearMessages()
  chat.conversations = []
  chat.error = null
  artifacts.clear()
  connectors.clear()
  projects.clear()
  await router.replace({ name: 'login' })
}

onMounted(async () => {
  if (!projects.projects.length && !projects.loading) await projects.initialize()
  if (!chat.conversations.length) await chat.getConversations()
})
</script>

<template>
  <AppLayout
    title="Profile"
    :username="auth.user?.username ?? null"
    :conversations="visibleConversations"
    :current-conversation-id="chat.currentConversation?.id ?? null"
    :busy="busy"
    :projects="projects.projects"
    :current-project-id="projects.currentProjectId"
    :create-project-error="projectCreationError"
    :project-creating="projectCreating"
    @create-conversation="createConversation"
    @select-conversation="selectConversation"
    @select-project="selectProject"
    @create-project="createProject"
  >
    <div class="min-h-0 flex-1 overflow-y-auto px-4 py-6 md:px-8">
      <div class="mx-auto grid w-full max-w-3xl gap-6">
        <header class="grid gap-1">
          <h1 class="text-2xl font-semibold">Profile</h1>
          <p class="text-sm text-muted-foreground">Account details and session controls.</p>
        </header>

        <section class="grid gap-4 rounded-xl border border-border bg-card p-4 md:p-6" aria-labelledby="account-heading">
          <div class="flex items-center gap-3">
            <span class="flex size-10 shrink-0 items-center justify-center rounded-full bg-secondary text-foreground">
              <Icon name="user" class="size-5" />
            </span>
            <div class="min-w-0">
              <h2 id="account-heading" class="text-lg font-semibold">Account</h2>
              <p class="text-sm text-muted-foreground">
                {{ auth.user ? `Signed in as ${auth.user.username}` : 'Active authenticated session' }}
              </p>
            </div>
          </div>

          <dl v-if="auth.user" class="grid gap-3 border-t border-border pt-4 text-sm sm:grid-cols-2">
            <div>
              <dt class="text-xs font-medium text-muted-foreground">Username</dt>
              <dd class="mt-1 font-medium text-foreground">{{ auth.user.username }}</dd>
            </div>
            <div>
              <dt class="text-xs font-medium text-muted-foreground">Email</dt>
              <dd class="mt-1 font-medium text-foreground">{{ auth.user.email }}</dd>
            </div>
          </dl>

          <div class="flex flex-wrap items-center justify-between gap-4 border-t border-border pt-4">
            <p class="text-sm text-muted-foreground">Sign out of this browser session.</p>
            <Button
              type="button"
              variant="destructive"
              class="gap-2"
              @click="signOut"
            >
              <Icon name="sign-out" />
              Sign Out
            </Button>
          </div>
        </section>
      </div>
    </div>
  </AppLayout>
</template>
