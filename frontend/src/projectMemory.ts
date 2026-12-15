import type { MemoryFile, ProjectMemory } from './types'

export interface MemoryTab {
  name: string
  content: string
  project?: ProjectMemory
}

// The server puts the primary project first. Use a separate key space for
// independent drafts even though all projects export PROJECT_MEMORY.md.
export function memoryTabs(files: MemoryFile[], projects: ProjectMemory[] = []): MemoryTab[] {
  return [
    ...projects.map(project => ({
      name: `project:${project.project_key}`, content: project.content, project,
    })),
    ...files,
  ]
}

export function projectBudget(content: string, project: ProjectMemory) {
  // Match Python len(str), including astral characters such as emoji.
  const count = [...content].length
  return { count, overSoft: count > project.soft_limit, overHard: count > project.hard_limit }
}
