<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { Conversation, ProjectSummary } from '@/types'
import { Button, Icon } from '@/components/ui'
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from '@/components/ui'
import { useSidebar } from '@/components/ui/sidebar/utils'
import { RouterLink } from 'vue-router'
import {
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuPortal,
  DropdownMenuRoot,
  DropdownMenuTrigger,
} from 'reka-ui'

const props = withDefaults(
  defineProps<{
    conversations?: Conversation[]
    currentConversationId?: string | null
    busy?: boolean
    username?: string | null
    projects?: ProjectSummary[]
    currentProjectId?: string | null
    createProjectError?: string | null
    projectCreating?: boolean
  }>(),
  {
    conversations: () => [],
    currentConversationId: null,
    busy: false,
    username: null,
    projects: () => [],
    currentProjectId: null,
    createProjectError: null,
    projectCreating: false,
  },
)

const emit = defineEmits<{
  createConversation: [title: string]
  selectConversation: [id: string]
  archiveConversation: [id: string]
  showArchivedConversations: []
  selectProject: [id: string]
  createProject: [name: string]
}>()

const { setOpen, state } = useSidebar()

const FEATURE_MENU_STORAGE_KEY = 'openship-feature-menu-open'

function readFeatureMenuOpen(): boolean {
  try {
    return localStorage.getItem(FEATURE_MENU_STORAGE_KEY) === 'true'
  } catch {
    return false
  }
}

function persistFeatureMenuOpen(open: boolean): void {
  try {
    localStorage.setItem(FEATURE_MENU_STORAGE_KEY, String(open))
  } catch {
    // Storage unavailable: menu state still applies for this session.
  }
}

const featureMenuOpen = ref(readFeatureMenuOpen())
const conversationHistoryTrigger = ref<HTMLButtonElement | null>(null)
const focusHistoryAfterArchiveId = ref<string | null>(null)
const showProjectMenu = ref(false)
const projectTrigger = ref<HTMLButtonElement | null>(null)
const projectMenu = ref<HTMLElement | null>(null)
const projectCreateDialog = ref<HTMLElement | null>(null)
const projectNameInput = ref<HTMLInputElement | null>(null)
const showCreateProject = ref(false)
const newProjectName = ref('')
const projectNameError = ref<string | null>(null)
const currentProject = computed(() =>
  props.projects.find((project) => project.id === props.currentProjectId) ?? props.projects[0] ?? null,
)

function expandSidebar() {
  setOpen(true)
}

function toggleFeatureMenu() {
  featureMenuOpen.value = !featureMenuOpen.value
  persistFeatureMenuOpen(featureMenuOpen.value)
}

function archiveConversation(id: string): void {
  focusHistoryAfterArchiveId.value = id
  emit('archiveConversation', id)
}

async function toggleProjectMenu() {
  showProjectMenu.value = !showProjectMenu.value
  if (showProjectMenu.value) {
    await nextTick()
    projectMenu.value?.querySelector<HTMLButtonElement>('[aria-checked="true"]')?.focus()
  }
}

function closeProjectMenu(returnFocus = false) {
  showProjectMenu.value = false
  if (returnFocus) void nextTick(() => projectTrigger.value?.focus())
}

async function openCreateProject() {
  closeProjectMenu()
  showCreateProject.value = true
  projectNameError.value = null
  await nextTick()
  projectNameInput.value?.focus()
}

function closeCreateProject(returnFocus = false) {
  showCreateProject.value = false
  newProjectName.value = ''
  projectNameError.value = null
  if (returnFocus) void nextTick(() => projectTrigger.value?.focus())
}

function submitProjectCreation() {
  const name = newProjectName.value.trim()
  if (!name) {
    projectNameError.value = 'Enter a project name.'
    return
  }
  if (name.length > 255) {
    projectNameError.value = 'Project names can have at most 255 characters.'
    return
  }
  projectNameError.value = null
  emit('createProject', name)
}

function onProjectMenuKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && showCreateProject.value) {
    event.preventDefault()
    closeCreateProject(true)
    return
  }
  if (event.key !== 'Escape' || !showProjectMenu.value) return
  event.preventDefault()
  closeProjectMenu(true)
}

function onDocumentClick(event: MouseEvent) {
  const target = event.target
  if (!(target instanceof Node)) return
  if (
    projectMenu.value?.contains(target) ||
    projectCreateDialog.value?.contains(target) ||
    projectTrigger.value?.contains(target)
  ) return
  closeProjectMenu()
  closeCreateProject()
}

onMounted(() => document.addEventListener('click', onDocumentClick))
onBeforeUnmount(() => document.removeEventListener('click', onDocumentClick))
watch(() => props.currentProjectId, (next, previous) => {
  if (next !== previous && showCreateProject.value) closeCreateProject()
})
watch(() => props.conversations.map((conversation) => conversation.id), (ids) => {
  const removedId = focusHistoryAfterArchiveId.value
  if (!removedId || ids.includes(removedId)) return
  focusHistoryAfterArchiveId.value = null
  void nextTick(() => conversationHistoryTrigger.value?.focus())
}, { flush: 'post' })
</script>

<template>
  <Sidebar collapsible="icon" class="z-50">
    <SidebarHeader
      class="h-14 shrink-0 flex-row items-center justify-start gap-2 border-b border-sidebar-border px-3 py-0 group-data-[collapsible=icon]:justify-center group-data-[collapsible=icon]:px-0"
    >
      <RouterLink
        :to="{ name: 'chat' }"
        aria-label="OpenShip"
        class="flex items-center gap-2 rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring group-data-[collapsible=icon]:justify-center"
      >
        <span
          class="flex size-7 shrink-0 items-center justify-center rounded-md bg-primary text-xs font-bold text-primary-foreground"
          aria-hidden="true"
        >
          OS
        </span>
        <span class="text-base font-semibold tracking-tight group-data-[collapsible=icon]:hidden">
          OpenShip
        </span>
      </RouterLink>
    </SidebarHeader>

    <div
      class="relative shrink-0 border-b border-sidebar-border px-3 py-2 group-data-[collapsible=icon]:hidden"
      @keydown="onProjectMenuKeydown"
    >
      <div class="text-xs text-sidebar-foreground/60">Project</div>
      <button
        ref="projectTrigger"
        type="button"
        data-testid="project-selector-trigger"
        aria-controls="project-selector-menu"
        aria-label="Select project"
        aria-haspopup="menu"
        :aria-expanded="showProjectMenu"
        class="flex w-full items-center gap-2 rounded-md text-left text-sm font-medium text-sidebar-foreground transition-colors hover:text-sidebar-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring"
        @click="toggleProjectMenu"
      >
        <Icon name="box" class="size-3 shrink-0" />
        <span class="min-w-0 flex-1 truncate">{{ currentProject?.name ?? 'No project available' }}</span>
        <Icon name="chevron-down" class="size-3 shrink-0 text-sidebar-foreground/60" />
      </button>
      <div
        v-if="showProjectMenu"
        ref="projectMenu"
        id="project-selector-menu"
        data-testid="project-selector-menu"
        role="menu"
        aria-label="Project choices"
        class="absolute left-2 right-2 top-full z-40 mt-1 rounded-lg border border-sidebar-border bg-popover p-1 text-popover-foreground shadow-lg"
      >
        <button
          v-for="project in props.projects"
          :key="project.id"
          type="button"
          role="menuitemradio"
          :aria-checked="project.id === currentProject?.id"
          :class="project.id === currentProject?.id ? 'text-primary' : 'text-popover-foreground'"
          class="flex w-full items-center gap-2 rounded-md px-2 py-2 text-left text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="emit('selectProject', project.id); closeProjectMenu(true)"
        >
          <Icon name="box" class="size-3 shrink-0" />
          <span class="min-w-0 flex-1 truncate">{{ project.name }}</span>
          <Icon v-if="project.id === currentProject?.id" name="check" class="size-3 shrink-0" />
        </button>
        <p v-if="!props.projects.length" class="px-2 py-2 text-xs text-muted-foreground">No owned projects are available.</p>
        <div class="my-1 border-t border-border" />
        <button
          type="button"
          role="menuitem"
          data-testid="create-project-trigger"
          class="flex w-full items-center gap-2 rounded-md px-2 py-2 text-left text-sm hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click.stop="openCreateProject"
        >
          <Icon name="plus" class="size-3 shrink-0" />
          <span>Create project</span>
        </button>
      </div>
      <div
        v-if="showCreateProject"
        ref="projectCreateDialog"
        role="dialog"
        aria-label="Create project"
        class="absolute left-2 right-2 top-full z-40 mt-1 grid gap-2 rounded-lg border border-sidebar-border bg-popover p-3 text-popover-foreground shadow-lg"
        @keydown="onProjectMenuKeydown"
      >
        <label for="new-project-name" class="text-sm font-medium">New project name</label>
        <input
          id="new-project-name"
          ref="projectNameInput"
          v-model="newProjectName"
          aria-label="New project name"
          maxlength="255"
          class="h-9 rounded-md border border-input bg-background px-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          :disabled="props.projectCreating"
          @keydown.enter.prevent="submitProjectCreation"
        />
        <p v-if="projectNameError || props.createProjectError" role="alert" class="text-xs text-destructive">
          {{ projectNameError ?? props.createProjectError }}
        </p>
        <div class="flex justify-end gap-2">
          <Button type="button" variant="ghost" size="sm" :disabled="props.projectCreating" @click="closeCreateProject(true)">Cancel</Button>
          <Button
            type="button"
            size="sm"
            aria-label="Create project"
            :disabled="props.projectCreating"
            @click="submitProjectCreation"
          >
            {{ props.projectCreating ? 'Creating…' : 'Create project' }}
          </Button>
        </div>
      </div>
    </div>

    <SidebarContent>
      <!-- New conversation control: immediately create, no title input. -->
      <div class="mt-2 shrink-0 px-2 pt-1 group-data-[collapsible=icon]:px-0">
        <Button
          class="w-full justify-start"
          :disabled="props.busy"
          aria-label="New Conversation"
          @click="emit('createConversation', 'New Conversation')"
        >
          <Icon name="plus" />
          <span class="group-data-[collapsible=icon]:hidden">New Conversation</span>
        </Button>
      </div>

      <!-- Conversation history -->
      <nav aria-label="Conversations" class="flex min-h-0 flex-1 flex-col">
        <!-- Conversation history (expanded mode only) -->
        <div class="mt-1 flex min-h-0 flex-1 flex-col px-2 group-data-[collapsible=icon]:px-0">
          <div class="flex shrink-0 items-center justify-between px-3 py-1 group-data-[collapsible=icon]:hidden">
            <span class="text-xs font-medium text-sidebar-foreground/60">Conversations</span>
            <DropdownMenuRoot>
              <DropdownMenuTrigger as-child>
                <button
                  ref="conversationHistoryTrigger"
                  type="button"
                  aria-label="Conversation history actions"
                  title="Conversation history actions"
                  class="inline-flex size-8 items-center justify-center rounded-md text-sidebar-foreground/70 hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring"
                >
                  <Icon name="ellipsis-v" />
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuPortal>
                <DropdownMenuContent
                  align="end"
                  side="bottom"
                  :side-offset="4"
                  class="z-50 min-w-48 rounded-md border border-border bg-popover p-1 text-popover-foreground shadow-md outline-none"
                >
                  <DropdownMenuItem
                    class="flex cursor-default select-none items-center rounded-sm px-2 py-1.5 text-sm outline-none focus:bg-accent"
                    @select="emit('showArchivedConversations')"
                  >
                    Archived conversations
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenuPortal>
            </DropdownMenuRoot>
          </div>
          <div
            v-if="props.busy && props.conversations.length === 0"
            class="px-3 py-2 text-xs text-sidebar-foreground/60"
          >
            Loading conversations...
          </div>
          <div
            v-else-if="props.conversations.length === 0"
            class="px-3 py-2 text-xs text-sidebar-foreground/60"
          >
            No conversations yet
          </div>
          <template v-else>
            <SidebarMenu class="group-data-[collapsible=icon]:hidden">
              <SidebarMenuItem
                v-for="conv in props.conversations"
                :key="conv.id"
                class="group/conv flex items-center gap-1"
              >
                <SidebarMenuButton
                  :is-active="conv.id === props.currentConversationId"
                  :disabled="props.busy"
                  class="w-auto min-w-0 flex-1 text-[13px]"
                  :title="conv.title"
                  :aria-label="`Open conversation ${conv.title}`"
                  @click="emit('selectConversation', conv.id)"
                >
                  <Icon name="comments" />
                  <span
                    data-testid="conversation-title"
                    :class="conv.id === props.currentConversationId ? 'font-semibold text-primary' : ''"
                  >{{ conv.title }}</span>
                </SidebarMenuButton>
                <button
                  type="button"
                  :data-active="String(conv.id === props.currentConversationId)"
                  :disabled="props.busy"
                  :title="`Archive conversation ${conv.title}`"
                  :aria-label="`Archive conversation ${conv.title}`"
                  :class="[
                    'conversation-archive-trigger size-6 shrink-0 items-center justify-center rounded-md text-destructive/80 transition-opacity hover:bg-destructive/10 hover:text-destructive focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-40 md:opacity-0 md:group-hover/conv:opacity-100 md:group-focus-within/conv:opacity-100',
                    conv.id === props.currentConversationId ? 'inline-flex opacity-100' : 'hidden md:inline-flex',
                  ]"
                  @click.stop="archiveConversation(conv.id)"
                >
                  <svg
                    class="size-3.5"
                    viewBox="0 0 12 12"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.35"
                    stroke-linecap="round"
                    aria-hidden="true"
                  >
                    <path d="M3 3l6 6M9 3l-6 6" />
                  </svg>
                </button>
              </SidebarMenuItem>
            </SidebarMenu>
          </template>
        </div>
      </nav>
    </SidebarContent>

    <!-- Footer: icon-mode expand button (only when sidebar is collapsed) -->
    <SidebarFooter
      v-if="state === 'collapsed'"
      class="shrink-0"
    >
      <Button
        variant="ghost"
        size="icon"
        class="w-full"
        aria-label="Expand sidebar"
        @click="expandSidebar"
      >
        <Icon name="bars" />
        <span class="sr-only">Expand sidebar</span>
      </Button>
    </SidebarFooter>

    <!-- Footer: expanded-mode collapsible feature menu -->
    <SidebarFooter
      v-if="state !== 'collapsed'"
      class="max-h-[calc(100dvh-8rem)] shrink-0 overflow-y-auto"
    >
      <div class="border-t border-sidebar-border pt-2">
        <SidebarMenu
          v-if="featureMenuOpen"
          id="sidebar-feature-menu"
          class="mb-2"
        >
          <SidebarMenuItem>
            <button
              type="button"
              disabled
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="sitemap" />
              <span>Workflows</span>
            </button>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <button
              type="button"
              disabled
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="wrench" />
              <span>Tools</span>
            </button>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <button
              type="button"
              disabled
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="book" />
              <span>Skills</span>
            </button>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <button
              type="button"
              disabled
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="box" />
              <span>Artifacts</span>
            </button>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <RouterLink
              to="/connectors"
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="link" />
              <span>Connectors</span>
            </RouterLink>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <button
              type="button"
              disabled
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="server" />
              <span>Resources</span>
            </button>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <button
              type="button"
              disabled
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="code" />
              <span>Git</span>
            </button>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <button
              type="button"
              disabled
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="cloud-upload" />
              <span>Terraform</span>
            </button>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <button
              type="button"
              disabled
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="bell" />
              <span>Alarms</span>
            </button>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <RouterLink
              v-if="props.currentProjectId"
              :to="{ name: 'project-settings', params: { projectId: props.currentProjectId } }"
              aria-label="Project Settings"
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 disabled:pointer-events-none disabled:opacity-50"
            >
              <Icon name="cog" />
              <span>Settings</span>
            </RouterLink>
            <RouterLink
              v-else
              to="/settings/global"
              aria-label="Global Settings"
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0"
            >
              <Icon name="cog" />
              <span>Settings</span>
            </RouterLink>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <RouterLink
              :to="{ name: 'profile' }"
              aria-label="Profile"
              class="flex w-full items-center gap-3 rounded-md border-1 border-transparent px-3 py-2 text-sm outline-hidden transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring [&>i]:shrink-0 [&.router-link-exact-active]:bg-sidebar-accent [&.router-link-exact-active]:font-medium [&.router-link-exact-active]:text-sidebar-accent-foreground"
            >
              <Icon name="user" />
              <span>Profile</span>
            </RouterLink>
          </SidebarMenuItem>
        </SidebarMenu>

        <button
          type="button"
          data-testid="feature-menu-toggle"
          aria-controls="sidebar-feature-menu"
          :aria-expanded="featureMenuOpen"
          :aria-label="featureMenuOpen ? 'Collapse feature menu' : 'Expand feature menu'"
          :title="featureMenuOpen ? 'Collapse feature menu' : 'Expand feature menu'"
          class="flex w-full items-center justify-between rounded-md px-3 py-2 text-sm text-sidebar-foreground transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring"
          @click="toggleFeatureMenu"
        >
          <span class="flex items-center gap-3">
            <Icon name="cog" class="size-4 shrink-0" />
            <span>Setting</span>
          </span>
          <Icon
            :name="featureMenuOpen ? 'chevron-down' : 'chevron-up'"
            class="size-3 shrink-0 text-sidebar-foreground/60"
          />
        </button>
      </div>
    </SidebarFooter>
  </Sidebar>
</template>

<style scoped>
@media (pointer: coarse) {
  .conversation-archive-trigger[data-active='true'] {
    display: inline-flex;
    opacity: 1;
  }

  .conversation-archive-trigger[data-active='true']:disabled {
    opacity: 0.4;
  }

  .conversation-archive-trigger[data-active='false'] {
    display: none;
  }
}
</style>
