import { useEffect, useRef, useState, type FormEvent } from 'react'
import ArchitectureGraph from './ArchitectureGraph'
import {
  askRepositoryQuestion, cancelStaging, cleanupDeployment, configureAutoscaling, disableAutoscaling, getAutoscaling, clearProjectWorkspace, deleteProject, createProject,
  deployProduction, initiateProduction, listApprovalHistory, deployStaging, getAnalysis,
  getFiles, getHealth, getMonitoringDashboard, getNotifications, markAllNotificationsRead, markNotificationRead, clearReadNotifications, getPipeline, getProject, getSystemStatus,
  listDeployments, listProjects,
  startAnalysis, syncLatestCommit,
  type Analysis, type ApprovalSummary, type Deployment, type GeneratedFile,
  type PipelineStep, type Project,
  type RepositoryAnswer, type MonitoringDashboard, type SystemStatus, type AutoscalingConfiguration, type AutoscalingStatus,
  type NotificationItem,
} from './api'

// ─── helpers ───────────────────────────────────────────────────────────────

type Page = 'overview' | 'monitoring' | 'repository' | 'assistant' | 'docker' | 'kubernetes' | 'logs'

const NAV_GROUPS: { label: string; items: { id: Page; label: string; icon: string }[] }[] = [
  { label: 'Workspace', items: [
    { id: 'overview', label: 'Overview', icon: '⌂' },
    { id: 'repository', label: 'Repository Intelligence', icon: '⌘' },
    { id: 'assistant', label: 'AI Assistant', icon: '✦' },
  ] },
  { label: 'Engineering', items: [
    { id: 'docker', label: 'Build & Container', icon: '▣' },
    { id: 'kubernetes', label: 'Deployments', icon: '⇧' },
    { id: 'logs', label: 'Activity', icon: '≡' },
  ] },
]

const PIPELINE_STEPS = [
  'Repository Analysis', 'Security', 'Docker', 'Kubernetes', 'Staging',
]

function statusColor(s: string) {
  if (s === 'completed') return 'text-emerald-400'
  if (s === 'failed') return 'text-red-400'
  if (s === 'running') return 'text-yellow-400'
  if (s === 'warning') return 'text-orange-400'
  return 'text-zinc-500'
}
function statusBg(s: string) {
  if (s === 'completed') return 'bg-emerald-500/10 text-emerald-400 border-emerald-500/20'
  if (s === 'failed') return 'bg-red-500/10 text-red-400 border-red-500/20'
  if (s === 'running') return 'bg-yellow-500/10 text-yellow-400 border-yellow-500/20'
  if (s === 'warning') return 'bg-orange-500/10 text-orange-400 border-orange-500/20'
  return 'bg-zinc-800 text-zinc-500 border-zinc-700'
}
function NavGlyph({ id }: { id: Page }) {
  const common = { fill: 'none', stroke: 'currentColor', strokeWidth: 1.7, strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const }
  const paths: Record<Page, React.ReactNode> = {
    overview: <><path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z" /></>,
    repository: <><path d="m8 7-5 5 5 5M16 7l5 5-5 5M14 4l-4 16" /></>,
    assistant: <><path d="m12 3 1.6 5.4L19 10l-5.4 1.6L12 17l-1.6-5.4L5 10l5.4-1.6L12 3Z" /><path d="m19 16 .8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8L19 16Z" /></>,
    docker: <><path d="m3 11 9-5 9 5v9l-9 2-9-2z" /><path d="m3 11 9 5 9-5M12 16v6M8 8l8 5M16 8 8 13" /></>,
    kubernetes: <><circle cx="12" cy="12" r="3" /><circle cx="5" cy="5" r="1.7" /><circle cx="19" cy="5" r="1.7" /><circle cx="5" cy="19" r="1.7" /><circle cx="19" cy="19" r="1.7" /><path d="m10 10-3.8-3.8M14 10l3.8-3.8M10 14l-3.8 3.8M14 14l3.8 3.8" /></>,
    monitoring: <><path d="M3 12h4l2.5-7 5 14 2.5-7h4" /></>,
    logs: <><path d="M8 6h13M8 12h13M8 18h13" /><circle cx="4" cy="6" r=".8" /><circle cx="4" cy="12" r=".8" /><circle cx="4" cy="18" r=".8" /></>,
  }
  return <svg viewBox="0 0 24 24" aria-hidden="true" {...common}>{paths[id]}</svg>
}
function stepIcon(s: string) {
  if (s === 'completed') return '✓'
  if (s === 'failed') return '✗'
  if (s === 'running') return '●'
  if (s === 'warning') return '⚠'
  return '○'
}

function formatWorkflowTime(value: string | null | undefined) {
  return value ? new Date(value).toLocaleString() : 'Not recorded'
}

function formatBytes(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return 'Not available'
  if (value < 1024) return `${Math.round(value)} B`
  const units = ['KiB', 'MiB', 'GiB', 'TiB']
  let amount = value / 1024
  let index = 0
  while (amount >= 1024 && index < units.length - 1) { amount /= 1024; index++ }
  return `${amount.toFixed(1)} ${units[index]}`
}

function friendlyError(message: string) {
  const normalized = message.replace(/\s+/g, ' ').trim()
  const lower = normalized.toLowerCase()
  if (lower.includes('docker build failed')) return 'The container could not be built. Review the deployment analysis for the dependency or build configuration that needs attention.'
  if (lower.includes('cluster not reachable') || lower.includes('kind create cluster')) return 'The local Kubernetes cluster is unavailable. Start the kind cluster, then retry staging.'
  if (lower.includes('crashloopbackoff')) return 'The application container starts but exits repeatedly. Review the deployment analysis for its detected entrypoint or configuration issue.'
  if (lower.includes('progress deadline') || lower.includes('rollout failed')) return 'Kubernetes did not report the service as ready in time. Review the deployment analysis for readiness, database, or startup configuration fixes.'
  if (lower.includes('module not found') || lower.includes('no module named')) return 'A required runtime dependency or application module is missing. Review the deployment analysis for the suggested project fix.'
  if (lower.includes('timed out')) return 'The operation took longer than expected. Check the deployment analysis and retry after the affected service is available.'
  return normalized.split(/(?<=[.!?])\s+/)[0].slice(0, 240) || 'The operation could not be completed. Review the deployment analysis and try again.'
}

// ─── sub-components ─────────────────────────────────────────────────────────

function Pill({ label, value }: { label: string; value: string | number | null | undefined }) {
  return (
    <div className="rounded border border-zinc-700 bg-zinc-800/60 px-3 py-2">
      <div className="text-[10px] font-medium uppercase tracking-wide text-zinc-500">{label}</div>
      <div className="mt-0.5 truncate text-sm font-medium text-zinc-200">{value ?? '—'}</div>
    </div>
  )
}

function SectionTitle({ children }: { children: React.ReactNode }) {
  return (
    <h2 className="mb-3 text-sm font-semibold tracking-tight text-zinc-200">
      {children}
    </h2>
  )
}

function TerminalBlock({ text, maxH = '14rem' }: { text: string; maxH?: string }) {
  const ref = useRef<HTMLPreElement>(null)
  useEffect(() => { if (ref.current) ref.current.scrollTop = ref.current.scrollHeight }, [text])
  return (
    <pre
      ref={ref}
      style={{ maxHeight: maxH }}
      className="overflow-auto rounded border border-zinc-700 bg-zinc-950 p-3 font-mono text-xs leading-relaxed text-zinc-300"
    >
      {text || <span className="text-zinc-600">No output</span>}
    </pre>
  )
}

function renderInlineFormatting(str: string): React.ReactNode {
  const parts = str.split(/(\*\*[^*]+\*\*|`[^`]+`)/g)
  return parts.map((part, i) => {
    if (part.startsWith('**') && part.endsWith('**')) {
      return <strong key={i} className="font-semibold text-zinc-100">{part.slice(2, -2)}</strong>
    }
    if (part.startsWith('`') && part.endsWith('`')) {
      return (
        <code key={i} className="rounded bg-zinc-800/80 px-1 py-0.5 font-mono text-[11px] text-sky-300 border border-zinc-700/50">
          {part.slice(1, -1)}
        </code>
      )
    }
    return part
  })
}

function FormattedText({ text, className = '' }: { text?: string | null; className?: string }) {
  if (!text) return null
  const lines = text.split('\n')
  return (
    <div className={`space-y-1.5 text-xs leading-relaxed ${className}`}>
      {lines.map((line, idx) => {
        const trimmed = line.trim()
        if (!trimmed) return <div key={idx} className="h-0.5" />
        if (trimmed.startsWith('### ')) {
          return (
            <h4 key={idx} className="text-[11px] font-semibold uppercase tracking-wider text-sky-400 mt-2">
              {trimmed.replace(/^###\s+/, '')}
            </h4>
          )
        }
        if (trimmed.startsWith('## ')) {
          return (
            <h3 key={idx} className="text-xs font-bold uppercase tracking-wider text-sky-300 mt-2.5 border-b border-zinc-800/80 pb-1">
              {trimmed.replace(/^##\s+/, '')}
            </h3>
          )
        }
        if (trimmed.startsWith('# ')) {
          return (
            <h2 key={idx} className="text-sm font-bold text-zinc-100 mt-2.5">
              {trimmed.replace(/^#\s+/, '')}
            </h2>
          )
        }
        if (trimmed.startsWith('* ') || trimmed.startsWith('- ')) {
          return (
            <div key={idx} className="flex gap-2 items-start ml-1 text-zinc-300">
              <span className="text-sky-400 font-bold shrink-0">•</span>
              <span>{renderInlineFormatting(trimmed.replace(/^[*-]\s+/, ''))}</span>
            </div>
          )
        }
        if (/^\d+\.\s+/.test(trimmed)) {
          const num = trimmed.match(/^(\d+)\.\s+/)?.[1]
          const content = trimmed.replace(/^\d+\.\s+/, '')
          return (
            <div key={idx} className="flex gap-2 items-start ml-1 text-zinc-300">
              <span className="text-amber-400 font-mono font-semibold shrink-0">{num}.</span>
              <span>{renderInlineFormatting(content)}</span>
            </div>
          )
        }
        return (
          <p key={idx} className="text-zinc-200">
            {renderInlineFormatting(line)}
          </p>
        )
      })}
    </div>
  )
}

// ─── main App ───────────────────────────────────────────────────────────────

function StagingProgress({ status, phase, logs }: { status: string; phase: string; logs: Array<{ time?: string; message?: string }> }) {
  const upper = status.toUpperCase()
  const latest = logs.at(-1)?.message
  const activity = `${latest || phase}`.toLowerCase()
  const labels = ['Queued', 'Source preparation', 'Image build', 'Staging services', 'Application rollout', 'Smoke verification']
  const step = upper === 'SUCCEEDED' || upper === 'HEALTHY'
    ? labels.length - 1
    : /smoke|verification/.test(activity) ? 5
      : /application rollout|waiting for application|rollout/.test(activity) ? 4
        : /starting staging|waiting for staging|applying kubernetes/.test(activity) ? 3
          : /building container|loading image/.test(activity) || upper === 'BUILDING' ? 2
            : /preparing repository|checking kubernetes/.test(activity) ? 1
              : upper === 'QUEUED' ? 0 : 1
  const width = upper === 'SUCCEEDED' || upper === 'HEALTHY' ? 100 : Math.round(step / (labels.length - 1) * 100)
  const failed = ['FAILED', 'CANCELLED'].includes(upper)
  return <div className="rounded border border-sky-800/50 bg-sky-950/20 p-4 text-xs">
    <div className="mb-2 flex items-center justify-between gap-3"><span className="font-medium text-sky-200">Staging deployment progress</span><span className={`font-mono ${failed ? 'text-red-300' : 'text-sky-300'}`}>{upper === 'SUCCEEDED' || upper === 'HEALTHY' ? 'Complete' : failed ? 'Needs attention' : `${step} of ${labels.length - 1} milestones`}</span></div>
    <div role="progressbar" aria-label="Staging deployment milestones" aria-valuemin={0} aria-valuemax={100} aria-valuenow={width} className="h-2 overflow-hidden rounded-full bg-zinc-800"><div className={`h-full rounded-full transition-[width] duration-300 ${failed ? 'bg-red-400' : 'bg-violet-400'}`} style={{ width: `${width}%` }} /></div>
    <div className="mt-2 grid grid-cols-2 gap-x-2 gap-y-1 text-[10px] text-zinc-500 sm:grid-cols-3 lg:grid-cols-6">{labels.map((label, index) => <span key={label} className={index < step || ((upper === 'SUCCEEDED' || upper === 'HEALTHY') && index === labels.length - 1) ? 'text-violet-200' : index === step ? failed ? 'text-red-300' : 'text-zinc-200' : ''}>{label}</span>)}</div>
    <p className={`mt-2 text-[11px] ${failed ? 'text-red-200' : 'text-sky-200/80'}`}>{latest || phase}</p>
  </div>
}

export default function App() {
  const [page, setPage] = useState<Page>('overview')
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const [headerMenu, setHeaderMenu] = useState<'search' | 'notifications' | 'project' | null>(null)
  const [projectSearch, setProjectSearch] = useState('')
  const [url, setUrl] = useState('')
  const [projects, setProjects] = useState<Project[]>([])
  const [selected, setSelected] = useState<Project | null>(null)
  const [analysis, setAnalysis] = useState<Analysis | null>(null)
  const [pipeline, setPipeline] = useState<PipelineStep[]>([])
  const [monitoringData, setMonitoringData] = useState<MonitoringDashboard | null>(null)
  const [notifications, setNotifications] = useState<NotificationItem[]>([])
  const [notificationUnread, setNotificationUnread] = useState(0)
  const [notificationsError, setNotificationsError] = useState<string | null>(null)
  const [notificationsLoading, setNotificationsLoading] = useState(false)
  const [monitoringProjectFilter, setMonitoringProjectFilter] = useState('all')
  const [monitoringDeploymentFilter, setMonitoringDeploymentFilter] = useState('all')
  const [monitoringTimeFilter, setMonitoringTimeFilter] = useState('24h')
  const [monitoringError, setMonitoringError] = useState<string | null>(null)
  const [monitoringLoading, setMonitoringLoading] = useState(false)
  const [files, setFiles] = useState<GeneratedFile[]>([])
  const [selectedFile, setSelectedFile] = useState<string | null>(null)
  const [deployments, setDeployments] = useState<Deployment[]>([])
  const [approvalHistory, setApprovalHistory] = useState<ApprovalSummary[]>([])
  const [autoscalingStatus, setAutoscalingStatus] = useState<AutoscalingStatus | null>(null)
  const [autoscalingConfig, setAutoscalingConfig] = useState<AutoscalingConfiguration>({ min_replicas: 1, max_replicas: 3, target_cpu_utilization: 70, target_memory_utilization: null, behavior: { scale_up_stabilization_seconds: 0, scale_down_stabilization_seconds: 300 } })
  const [autoscalingBusy, setAutoscalingBusy] = useState(false)
  const [autoscalingError, setAutoscalingError] = useState<string | null>(null)
  const [qaResult, setQaResult] = useState<RepositoryAnswer | null>(null)
  const [qaConversation, setQaConversation] = useState<{ question: string; answer: string; sources: RepositoryAnswer['sources'] }[]>([])
  const [question, setQuestion] = useState('What framework does this project use?')
  const [systemStatus, setSystemStatus] = useState<SystemStatus | null>(null)
  const deploymentTarget = 'remote'
  const [apiOk, setApiOk] = useState<boolean | null>(null)
  const [busy, setBusy] = useState(false)
  const [deploying, setDeploying] = useState(false)
  const [cancelingStaging, setCancelingStaging] = useState(false)
  const [deployingProd, setDeployingProd] = useState(false)
  const [askingQuestion, setAskingQuestion] = useState(false)
  const [assistantError, setAssistantError] = useState<string | null>(null)
  const [showDeleteProject, setShowDeleteProject] = useState(false)
  const [deletingProject, setDeletingProject] = useState(false)
  const [projectDeleteResult, setProjectDeleteResult] = useState<string | null>(null)
  const [projectDeleteSucceeded, setProjectDeleteSucceeded] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [logs, setLogs] = useState<Array<{ tag: string; text: string; ts: string }>>([])
  const selectedProjectId = useRef<number | null>(null)
  const headerActionsRef = useRef<HTMLDivElement | null>(null)
  const pollStartedAt = useRef<Record<number, number>>({})
  const autoscalingFormInitialized = useRef<Record<number, boolean>>({})
  const autoscalingDeploymentId = deployments.find(d => ['remote_staging', 'staging', 'production_green'].includes(d.deployment_type) && ['SUCCEEDED', 'healthy', 'staging_healthy', 'production_healthy', 'awaiting_approval'].includes(d.status))?.id ?? null

  useEffect(() => {
    setHeaderMenu(null)
  }, [page])

  useEffect(() => {
    if (!headerMenu) return
    const closeOnOutsidePointer = (event: PointerEvent) => {
      if (!headerActionsRef.current?.contains(event.target as Node)) setHeaderMenu(null)
    }
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setHeaderMenu(null)
    }
    document.addEventListener('pointerdown', closeOnOutsidePointer)
    document.addEventListener('keydown', closeOnEscape)
    return () => {
      document.removeEventListener('pointerdown', closeOnOutsidePointer)
      document.removeEventListener('keydown', closeOnEscape)
    }
  }, [headerMenu])

  useEffect(() => {
    if (page !== 'kubernetes' || !selected || autoscalingDeploymentId == null) { setAutoscalingStatus(null); return }
    let stopped = false
    const load = () => getAutoscaling(selected.id, autoscalingDeploymentId).then(data => {
      if (stopped) return
      setAutoscalingStatus(data)
      setAutoscalingError(null)
      const config = data.configuration?.config
      if (config && !autoscalingFormInitialized.current[autoscalingDeploymentId]) {
        setAutoscalingConfig(config)
        autoscalingFormInitialized.current[autoscalingDeploymentId] = true
      }
    }).catch(err => { if (!stopped) setAutoscalingError(err instanceof Error ? err.message : 'Autoscaling status unavailable') })
    void load()
    const timer = window.setInterval(() => void load(), 30000)
    return () => { stopped = true; window.clearInterval(timer) }
  }, [page, selected?.id, autoscalingDeploymentId])

  const log = (tag: string, text: string) =>
    setLogs(p => [...p.slice(-500), { tag, text, ts: new Date().toLocaleTimeString() }])

  // On mount
  useEffect(() => {
    getHealth().then(() => setApiOk(true)).catch(() => setApiOk(false))
    listProjects().then(setProjects).catch(() => setProjects([]))
    getSystemStatus().then(setSystemStatus).catch(() => setSystemStatus(null))
  }, [])

  useEffect(() => {
    let active = true
    let inFlight = false
    const refreshNotifications = async () => {
      if (inFlight) return
      inFlight = true
      setNotificationsLoading(current => current || notifications.length === 0)
      try {
        const result = await getNotifications()
        if (active) { setNotifications(result.items); setNotificationUnread(result.unread_count); setNotificationsError(null) }
      } catch (err) {
        if (active) setNotificationsError(err instanceof Error ? err.message : 'Notifications could not be loaded.')
      } finally {
        if (active) setNotificationsLoading(false)
        inFlight = false
      }
    }
    void refreshNotifications()
    const timer = window.setInterval(() => void refreshNotifications(), 45000)
    return () => { active = false; window.clearInterval(timer) }
  }, [])

  useEffect(() => {
  }, [systemStatus?.deployment_target])

  useEffect(() => {
    const timer = window.setInterval(() => {
      getSystemStatus().then(setSystemStatus).catch(() => setSystemStatus(null))
    }, 60000)
    return () => window.clearInterval(timer)
  }, [])

  // Keep overview cards and the selected-project sidebar on the same persisted
  // project state when a manager acts in the separate mobile application.
  useEffect(() => {
    let closed = false
    const refreshProjects = async () => {
      try {
        const fresh = await listProjects()
        if (closed) return
        setProjects(fresh)
        setSelected(current => {
          const replacement = current ? fresh.find(project => project.id === current.id) : undefined
          return replacement ? { ...current!, status: replacement.status } : current
        })
      } catch {
        // A read refresh must not replace a page-specific error with a global one.
      }
    }
    const timer = window.setInterval(() => void refreshProjects(), 15000)
    return () => { closed = true; window.clearInterval(timer) }
  }, [])

  useEffect(() => {
    if (!selected || page !== 'kubernetes') return
    const projectId = selected.id
    let active = true
    const refreshApprovalState = () => {
      listApprovalHistory(projectId).then(result => {
        if (active && selectedProjectId.current === projectId) setApprovalHistory(result.items)
      }).catch(() => undefined)
    }
    refreshApprovalState()
    const timer = window.setInterval(refreshApprovalState, 15000)
    return () => { active = false; window.clearInterval(timer) }
  }, [selected?.id, page])

  // Poll serially while a server-side operation is active. Stop after 30 minutes.
  useEffect(() => {
    if (!selected) return
    const isBusy = selected.status === 'deploying' || selected.status === 'staging_cancel_requested' || selected.status === 'deploying_green' || selected.status === 'production_deploying' || selected.status === 'analyzing'
    if (!isBusy) {
      delete pollStartedAt.current[selected.id]
      return
    }
    pollStartedAt.current[selected.id] ??= Date.now()
    let stopped = false
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      if (stopped) return
      if (Date.now() - pollStartedAt.current[selected.id] > 30 * 60 * 1000) {
        setError('This operation is still running after 30 minutes. Polling stopped; refresh the project to check its latest state.')
        return
      }
      try {
        const [fresh, freshPipeline, freshDeployments] = await Promise.all([
          getProject(selected.id), getPipeline(selected.id), listDeployments(selected.id),
        ])
        if (selectedProjectId.current !== selected.id) return
        setSelected(fresh)
        setPipeline(freshPipeline)
        setDeployments(freshDeployments)
        setProjects(current => current.map(project => project.id === fresh.id ? fresh : project))
        const operationActive = ['deploying', 'staging_cancel_requested', 'deploying_green', 'production_deploying', 'analyzing'].includes(fresh.status)
        if (!operationActive) {
          await loadProject(fresh)
          return
        }
      } catch (err) {
        setError(`Could not refresh operation status: ${String((err as Error).message || err)}`)
      }
      if (!stopped) timer = setTimeout(poll, 6000)
    }
    timer = setTimeout(poll, 6000)
    return () => { stopped = true; clearTimeout(timer) }
  }, [selected?.id, selected?.status])

  // Sync sub-results from analysis_result
  useEffect(() => {
    setQaResult(null)
    setQaConversation([])
  }, [selected?.id, analysis?.created_at])

  async function loadProject(project: Project, isManual = false) {
    if (isManual) setError(null)
    selectedProjectId.current = project.id
    setSelected(project)
  const [a, steps, fresh, generated, deps, approvals] = await Promise.all([
      getAnalysis(project.id),
      getPipeline(project.id),
      getProject(project.id),
      getFiles(project.id),
      listDeployments(project.id),
      listApprovalHistory(project.id).catch(() => ({ items: [], count: 0 })),
    ])
    if (selectedProjectId.current !== project.id) return
    setAnalysis(a)
    setPipeline(steps)
    setSelected(fresh)
    setFiles(generated)
    setSelectedFile(prev => {
      if (!prev) return generated[0]?.filename ?? null
      return generated.some(f => f.filename === prev) ? prev : generated[0]?.filename ?? null
    })
    setDeployments(deps)
    setApprovalHistory(approvals.items)
    setProjects(prev => prev.map(p => p.id === fresh.id ? fresh : p))
  }

  function monitoringSince() {
    if (monitoringTimeFilter === 'all') return null
    const hours = monitoringTimeFilter === '1h' ? 1 : monitoringTimeFilter === '24h' ? 24 : 24 * 7
    return new Date(Date.now() - hours * 60 * 60 * 1000).toISOString()
  }

  async function loadMonitoring() {
    setMonitoringLoading(true)
    try {
      const result = await getMonitoringDashboard({
        project_id: monitoringProjectFilter === 'all' ? null : Number(monitoringProjectFilter),
        deployment_id: monitoringDeploymentFilter === 'all' ? null : Number(monitoringDeploymentFilter),
        since: monitoringSince(), limit: 200,
      })
      setMonitoringData(result)
      setMonitoringError(null)
    } catch (err) {
      setMonitoringError(err instanceof Error ? err.message : 'Monitoring data is unavailable')
    } finally {
      setMonitoringLoading(false)
    }
  }

  useEffect(() => {
    if (page !== 'monitoring') return
    let closed = false
    let timer: ReturnType<typeof setInterval>
    const refresh = async () => {
      if (closed) return
      await loadMonitoring()
    }
    void refresh()
    timer = setInterval(refresh, 30000)
    return () => { closed = true; clearInterval(timer) }
  }, [page, monitoringProjectFilter, monitoringDeploymentFilter, monitoringTimeFilter])

  async function onManualReanalysis() {
    const target = monitoringProjectFilter !== 'all'
      ? projects.find(project => project.id === Number(monitoringProjectFilter))
      : selected
    if (!target) { setMonitoringError('Choose a project before starting analysis.'); return }
    setBusy(true)
    setMonitoringError(null)
    try {
      await startAnalysis(target.id)
      await loadProject(target)
      await loadMonitoring()
    } catch (err) {
      setMonitoringError(err instanceof Error ? err.message : 'Analysis could not be started')
    } finally {
      setBusy(false)
    }
  }

  async function onSyncLatestCommit() {
    if (!selected) return
    setBusy(true)
    setError(null)
    try {
      const result = await syncLatestCommit(selected.id)
      await loadProject(selected, true)
      log('Repository', result.message)
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Repository sync failed'
      setError(message)
      log('Repository', `Sync error: ${message}`)
    } finally {
      setBusy(false)
    }
  }

  async function onAnalyze(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError(null)
    log('Analysis', `Starting analysis for ${url}`)
    try {
      const project = await createProject(url.trim())
      selectedProjectId.current = project.id
      setSelected(project)
      setProjects(prev => [project, ...prev.filter(p => p.id !== project.id)])
      log('Analysis', 'Repository cloned — running pipeline…')
      const result = await startAnalysis(project.id)
      setAnalysis(result)
      const [steps, fresh, generated, deps] = await Promise.all([
        getPipeline(project.id), getProject(project.id),
        getFiles(project.id), listDeployments(project.id),
      ])
      setPipeline(steps)
      setSelected(fresh)
      setFiles(generated)
      setSelectedFile(generated[0]?.filename ?? null)
      setDeployments(deps)
      setProjects(prev => prev.map(p => p.id === fresh.id ? fresh : p))
      log('Analysis', `Done — ${result.language} / ${result.framework}`)
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Analysis failed'
      setError(msg)
      log('Analysis', `ERROR: ${msg}`)
      if (selected) getPipeline(selected.id).then(setPipeline).catch(() => undefined)
    } finally {
      setBusy(false)
    }
  }

  async function onAsk(e: FormEvent) {
    e.preventDefault()
    if (!selected || !question.trim()) return
    setAskingQuestion(true)
    setAssistantError(null)
    log('Q&A', `Question: ${question}`)
    try {
      const result = await askRepositoryQuestion(selected.id, question.trim(), undefined,
        qaConversation.slice(-6).map(turn => ({ question: turn.question, answer: turn.answer })))
      setQaResult(result)
      setQaConversation(turns => [...turns.slice(-11), { question: question.trim(), answer: result.answer, sources: result.sources }])
      log('Q&A', `Answer received (${result.sources.length} sources)`)
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Q&A failed'
      setAssistantError(msg)
      log('Q&A', `ERROR: ${msg}`)
    } finally {
      setAskingQuestion(false)
    }
  }

  async function onConfirmDeleteProject() {
    if (!selected || deletingProject) return
    setDeletingProject(true)
    setProjectDeleteResult(null)
    setProjectDeleteSucceeded(false)
    setError(null)
    try {
      // The dialog is the deliberate confirmation; the backend still checks the
      // project identity and all active-operation/resource safeguards.
      const result = await deleteProject(selected.id, selected.repository_name)
      setProjectDeleteResult(result.message)
      setProjectDeleteSucceeded(true)
      setProjects(await listProjects())
    } catch (err) {
      setProjectDeleteResult(err instanceof Error ? err.message : 'Project deletion failed')
    } finally {
      setDeletingProject(false)
    }
  }

  async function onDeployStaging() {
    if (!selected) return
    setDeploying(true)
    setError(null)
    log('Docker/K8s', 'Starting staging deployment…')
    try {
      await deployStaging(selected.id, deploymentTarget)
      const [steps, fresh, deps] = await Promise.all([
        getPipeline(selected.id), getProject(selected.id), listDeployments(selected.id),
      ])
      setPipeline(steps)
      setSelected(fresh)
      setDeployments(deps)
      setProjects(prev => prev.map(p => p.id === fresh.id ? fresh : p))
      log('Docker/K8s', 'Staging deployment initiated (running in background)')
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Deploy failed'
      setError(msg)
      log('Docker/K8s', `ERROR: ${msg}`)
      if (selected) getPipeline(selected.id).then(setPipeline).catch(() => undefined)
    } finally {
      setDeploying(false)
    }
  }

  async function onCancelStaging() {
    if (!selected) return
    setCancelingStaging(true)
    setError(null)
    try {
      const result = await cancelStaging(selected.id)
      log('Docker/K8s', result.message)
      const [steps, fresh] = await Promise.all([getPipeline(selected.id), getProject(selected.id)])
      setPipeline(steps)
      setSelected(fresh)
      setProjects(prev => prev.map(p => p.id === fresh.id ? fresh : p))
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Unable to cancel staging'
      setError(msg)
      log('Docker/K8s', `Cancellation error: ${msg}`)
    } finally {
      setCancelingStaging(false)
    }
  }

  async function onRequestReleaseApproval() {
    if (!selected) return
    if (!window.confirm('Request manager review for the verified staging release? This creates a pending approval request; it does not start production deployment.')) return
    setDeployingProd(true)
    setError(null)
    try {
      const result = await deployProduction(selected.id)
      log('Release', result.message || `Approval request ${result.status}`)
      window.alert(result.message || `Approval request ${result.status}`)
      const fresh = await getProject(selected.id)
      setSelected(fresh)
      const approvalData = await listApprovalHistory(selected.id).catch(() => ({ items: [], count: 0 }))
      setApprovalHistory(approvalData.items)
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Approval request could not be submitted'
      setError(message)
      log('Release', `Approval request error: ${message}`)
    } finally {
      setDeployingProd(false)
    }
  }

  async function onInitiateProduction() {
    if (!selected) return
    if (!window.confirm('Start production promotion for the manager-approved release? CodeDeck will deploy the approved staging image and report the rollout result.')) return
    setDeployingProd(true)
    setError(null)
    try {
      const result = await initiateProduction(selected.id)
      log('Release', result.message)
      window.alert(result.message)
      await loadProject(selected)
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Production promotion could not be started'
      setError(message)
      log('Release', `Production initiation error: ${message}`)
    } finally {
      setDeployingProd(false)
    }
  }

  // ── derived ─────────────────────────────────────────────────────────────
  const pipelineMap = Object.fromEntries(pipeline.map(s => [s.name, s]))
  const extra = (analysis?.analysis_result ?? {}) as Record<string, unknown>
  const repositoryIntel = extra.repository_intelligence as {
    dependencies?: { name: string; version: string; ecosystem: string; manifest: string }[]
    outdated_dependencies?: { package: string; installed_version: string; declared_version: string; manifest: string }[]
    vulnerability_analysis?: { source: string; status: string; checked_at: string | null; message: string; vulnerability_count: number; severity_counts: Record<string, number>; findings: { package: string; installed_version: string; vulnerable_range: string; severity: string; id: string; aliases: string[]; description: string; fixed_version: string | null; references: string[] }[] }
    architecture?: { status: string; file_count: number; truncated: boolean; nodes: { id: string; label: string; kind: string; file_path: string | null; file_count: number; source_paths: string[] }[]; edges: { source: string; target: string; kind: string; evidence_count: number }[] }
    quality_findings?: { kind: string; priority: string; path: string; line: number; title: string; evidence: string; suggestion: string }[]
    impact_analysis?: { status: string; evidence: string; changed_files: string[]; affected_modules: string[]; related_tests: string[]; risks: { category: string; confidence: string; message: string }[]; recommended_tests: string[] }
  } | undefined
  const dockerResult = extra.docker_result as { message?: string; dockerfile?: string } | undefined
  const deploymentContract = extra.deployment_contract as {
    status?: string; target?: string; preview_path?: string; entrypoint?: string | null; summary?: string
    checks?: Array<{ name: string; status: string; message: string }>
  } | undefined
  const detectedServices = Array.isArray(analysis?.detected_services)
    ? analysis.detected_services.join(', ')
    : Array.isArray(analysis?.analysis_result?.detected_services)
      ? (analysis.analysis_result.detected_services as string[]).join(', ')
      : 'backend, frontend'
  const latestDeployment = deployments[0]
  const latestStagingDeployment = deployments.find(d => ['remote_staging', 'staging'].includes(d.deployment_type))
  // Keep a verified staging release actionable even when an unrelated retry
  // later failed. Deployment history is ordered newest-first.
  const latestVerifiedStagingDeployment = deployments.find(d =>
    ['remote_staging', 'staging'].includes(d.deployment_type) &&
    ['SUCCEEDED', 'HEALTHY', 'STAGING_HEALTHY'].includes(d.status.toUpperCase())
  )
  const latestApproval = approvalHistory[0]
  const stagingSucceeded = Boolean(latestVerifiedStagingDeployment)
  const approvalForCurrentStaging = latestVerifiedStagingDeployment
    ? approvalHistory.find(approval => approval.staging_deployment?.id === latestVerifiedStagingDeployment.id)
    : undefined
  const awaitingManagerApproval = approvalForCurrentStaging?.status === 'Awaiting Approval'
  const releaseApproved = approvalForCurrentStaging?.status === 'Approved' && approvalForCurrentStaging.decision === 'approved'
  // A staging completion already creates release tracking in "Verification
  // Pending". That is precisely the state the developer action advances to
  // the manager's inbox; it must not hide the request button.
  const canRequestManagerApproval = stagingSucceeded && (!approvalForCurrentStaging || ['Draft', 'Staging', 'Verification Pending'].includes(approvalForCurrentStaging.status))
  const stagingForCurrentAnalysis = Boolean(stagingSucceeded && analysis?.created_at && latestVerifiedStagingDeployment?.created_at &&
    new Date(latestVerifiedStagingDeployment.created_at).getTime() >= new Date(analysis.created_at).getTime())
  const latestDeploymentImage = (latestDeployment?.details as { image?: string } | null)?.image
  const stagingDetails = (latestVerifiedStagingDeployment?.details ?? {}) as {
    smoke?: Record<string, unknown>; smoke_test?: Record<string, unknown>;
    result?: { smoke?: Record<string, unknown> }
  }
  const smokeResult = stagingDetails.smoke ?? stagingDetails.smoke_test ?? stagingDetails.result?.smoke
  const remoteApplicationUrl = typeof smokeResult?.url === 'string' ? smokeResult.url : null
  const failureAnalysis = (latestDeployment?.details as { failure_analysis?: Record<string, unknown> } | null)?.failure_analysis
  const stagingStep = pipelineMap['Staging']
  const stagingPhase = stagingStep?.result ?? 'Queued for staging deployment'
  const remoteStagingActive = ['QUEUED', 'RUNNING', 'BUILDING', 'DEPLOYING', 'VERIFYING'].includes((latestStagingDeployment?.status ?? '').toUpperCase())
  const staleCancellation = selected?.status === 'staging_cancel_requested' && !remoteStagingActive
  const stagingIsActive = !staleCancellation && (selected?.status === 'deploying' || selected?.status === 'staging_cancel_requested' || stagingStep?.status === 'running')
  const selectedDisplayStatus = latestApproval?.status === 'Production Healthy' ? 'in production'
    : latestApproval?.status === 'Production Deploying' ? 'production deploying'
      : latestApproval?.status === 'Approved' ? 'release approved by manager'
        : latestApproval?.status === 'Awaiting Approval' ? 'awaiting manager approval'
          : selected?.status?.replaceAll('_', ' ') ?? '—'

  // ── sidebar ─────────────────────────────────────────────────────────────
  const NAV = NAV_GROUPS.flatMap(group => group.items)

  return (
    <div className="codedeck-workspace flex h-screen overflow-hidden bg-zinc-950 text-zinc-200 font-sans">
      {/* ── Sidebar ── */}
      <aside className={`codedeck-sidebar flex shrink-0 flex-col border-r border-zinc-800 bg-zinc-900 ${sidebarCollapsed ? 'sidebar-collapsed' : ''}`}>
        {/* Brand */}
        <div className="sidebar-brand border-b border-zinc-800 px-4 py-4">
          <div className="brand-lockup">
            <div className="brand-mark" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none"><path d="m8 7-5 5 5 5M16 7l5 5-5 5M14 4l-4 16" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" /></svg></div>
            {!sidebarCollapsed && <div className="brand-copy"><div className="text-[15px] font-semibold tracking-tight text-white">CodeDeck</div><div className="mt-0.5 text-[10px] text-zinc-500">Engineering workspace</div></div>}
          </div>
          <button className="sidebar-collapse-button" onClick={() => setSidebarCollapsed(value => !value)} aria-label={sidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar'} title={sidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}>{sidebarCollapsed ? '›' : '‹'}</button>
        </div>

        {/* Repo selector */}
        <div className="sidebar-project border-b border-zinc-800 px-3 py-3">
          <div className="text-[10px] uppercase tracking-widest text-zinc-600 mb-1">Repository</div>
          {selected ? (
            <div className="text-xs text-zinc-300 truncate" title={selected.repository_url}>
              {selected.repository_name}
            </div>
          ) : (
            <div className="text-xs text-zinc-600">None loaded</div>
          )}
          <div className={`mt-1 text-[10px] font-mono ${
            selectedDisplayStatus === 'in production' || selectedDisplayStatus === 'release approved by manager' || selected?.status === 'ready' || selected?.status === 'staging_healthy'
              ? 'text-emerald-500' : selected?.status === 'failed' ? 'text-red-500'
              : selected?.status === 'analyzing' || selected?.status === 'deploying' ? 'text-yellow-500'
              : 'text-zinc-600'
          }`}>
            {selected ? selectedDisplayStatus : 'idle'}
          </div>
        </div>

        {/* Nav */}
        <nav className="flex-1 overflow-y-auto py-3" aria-label="Main navigation">
          {NAV_GROUPS.map(group => <div key={group.label} className="nav-group mb-4">
            <div className="nav-group-label px-5 pb-1.5 text-[9px] font-semibold uppercase tracking-[.16em] text-zinc-600">{group.label}</div>
            {group.items.map(({ id, label }) => (
              <button
                key={id}
                onClick={() => { setHeaderMenu(null); setPage(id) }}
                className={`flex w-full items-center gap-2.5 px-4 py-2 text-xs transition-colors ${
                  page === id
                    ? 'bg-zinc-800 text-white'
                    : 'text-zinc-500 hover:bg-zinc-800/50 hover:text-zinc-300'
                }`}
                title={sidebarCollapsed ? label : undefined}
                aria-label={label}
                aria-current={page === id ? 'page' : undefined}
              >
                <span className="nav-icon" aria-hidden="true"><NavGlyph id={id} /></span>
                <span className="nav-item-label">{label}</span>
              </button>
            ))}
          </div>)}
        </nav>

        {/* Platform-wide health belongs outside the selected-repository workflow. */}
        <div className="border-t border-zinc-800 px-2 py-3">
          <button
            type="button"
            onClick={() => { setHeaderMenu(null); setPage('monitoring') }}
            className={`global-monitoring-button flex w-full items-center gap-2.5 px-3 py-2 text-xs ${page === 'monitoring' ? 'active' : ''}`}
            aria-current={page === 'monitoring' ? 'page' : undefined}
            title={sidebarCollapsed ? 'Platform monitoring' : undefined}
          >
            <span className="nav-icon" aria-hidden="true"><NavGlyph id="monitoring" /></span>
            <span className="nav-item-label"><strong>Platform monitoring</strong><small>CodeDeck & cluster health</small></span>
          </button>
        </div>

        {/* API status */}
        <div className="border-t border-zinc-800 px-4 py-3">
          <div className={`flex items-center gap-2 text-[10px] ${apiOk ? 'text-emerald-500' : apiOk === false ? 'text-red-500' : 'text-zinc-600'}`}>
            <span className={`h-1.5 w-1.5 rounded-full ${apiOk ? 'bg-emerald-500' : apiOk === false ? 'bg-red-500' : 'bg-zinc-600'}`} />
            API {apiOk === null ? '…' : apiOk ? 'online' : 'offline'}
          </div>
        </div>
      </aside>

      {/* ── Main content ── */}
      <div className="flex flex-1 flex-col overflow-hidden">
        {/* Top bar */}
        <header className="codedeck-topbar flex shrink-0 items-center justify-between border-b border-zinc-800 bg-zinc-900 px-6 py-3">
          <div className="flex items-center gap-3">
            <span className="text-xs uppercase tracking-widest text-zinc-500">{NAV.find(n => n.id === page)?.label}</span>
          </div>
          <div ref={headerActionsRef} className="codedeck-header-actions flex items-center gap-3">
            <div className="relative header-menu header-search">
              <button type="button" aria-expanded={headerMenu === 'search'} aria-controls="project-search-menu" aria-label="Search projects" title="Search projects" onClick={() => setHeaderMenu(current => current === 'search' ? null : 'search')} className="cursor-pointer rounded border border-zinc-700 bg-zinc-800 px-2.5 py-1.5 text-xs text-zinc-300">⌕ <span className="search-hint">Search projects</span></button>
              {headerMenu === 'search' && <div id="project-search-menu" role="dialog" aria-label="Search connected projects" className="header-menu-panel absolute right-0 mt-2 w-[min(22rem,calc(100vw-5rem))] rounded-lg border border-zinc-700 bg-zinc-900 p-2 shadow-2xl">
                <input autoFocus value={projectSearch} onChange={event => setProjectSearch(event.target.value)} placeholder="Find a connected repository…" aria-label="Search connected projects" className="w-full rounded border border-zinc-700 bg-zinc-950 px-3 py-2 text-xs text-zinc-100 placeholder-zinc-600" />
                <div className="mt-2 max-h-64 overflow-y-auto">
                  {projects.filter(project => project.repository_name.toLowerCase().includes(projectSearch.toLowerCase()) || project.repository_url.toLowerCase().includes(projectSearch.toLowerCase())).slice(0, 12).map(project => <button key={project.id} type="button" onClick={async () => { setHeaderMenu(null); try { await loadProject(project, true); setPage('repository'); setProjectSearch('') } catch (err) { setError(err instanceof Error ? err.message : 'Project could not be loaded') } }} className="flex w-full items-center justify-between rounded px-2.5 py-2 text-left text-xs text-zinc-300 hover:bg-zinc-800"><span className="truncate">{project.repository_name}</span><span className="ml-2 shrink-0 text-[10px] text-zinc-500">{project.status}</span></button>)}
                  {projects.length === 0 && <p className="px-2.5 py-3 text-xs text-zinc-500">No connected projects yet.</p>}
                  {projects.length > 0 && !projects.some(project => project.repository_name.toLowerCase().includes(projectSearch.toLowerCase()) || project.repository_url.toLowerCase().includes(projectSearch.toLowerCase())) && <p className="px-2.5 py-3 text-xs text-zinc-500">No repositories match that search.</p>}
                </div>
              </div>}
            </div>
            <div className="relative header-menu">
              <button type="button" aria-expanded={headerMenu === 'notifications'} aria-controls="notifications-menu" aria-label={`Notifications, ${notificationUnread} unread`} onClick={() => setHeaderMenu(current => current === 'notifications' ? null : 'notifications')} className="cursor-pointer rounded border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-xs font-semibold text-zinc-200">
                Notifications{notificationUnread > 0 ? <span className="ml-2 rounded-full bg-violet-200 px-1.5 py-0.5 text-[10px] font-bold text-violet-950">{notificationUnread}</span> : null}
              </button>
              {headerMenu === 'notifications' && <div id="notifications-menu" role="dialog" aria-label="Notifications" className="header-menu-panel absolute right-0 mt-2 max-h-[70vh] w-[min(24rem,calc(100vw-5rem))] overflow-y-auto rounded-lg border border-zinc-200 bg-white p-2 shadow-xl">
                <div className="flex items-center justify-between border-b border-zinc-100 px-2 py-2">
                  <strong className="text-xs text-zinc-900">Notifications</strong>
                  <div className="flex items-center gap-3">
                    {notificationUnread > 0 && <button className="text-[10px] font-semibold text-violet-800" onClick={async () => {
                      try { await markAllNotificationsRead(); setNotifications(items => items.map(item => ({ ...item, read_at: new Date().toISOString() }))); setNotificationUnread(0) }
                      catch (err) { setNotificationsError(err instanceof Error ? err.message : 'Could not update notifications.') }
                    }}>Mark all read</button>}
                    {notifications.some(item => item.read_at) && <button className="text-[10px] font-semibold text-zinc-600 hover:text-zinc-950" onClick={async () => {
                      try { await clearReadNotifications(); setNotifications(items => items.filter(item => !item.read_at)) }
                      catch (err) { setNotificationsError(err instanceof Error ? err.message : 'Could not clear older notifications.') }
                    }}>Clear read</button>}
                  </div>
                </div>
                {notificationsError ? <p role="alert" className="px-2 py-3 text-xs text-red-700">{notificationsError}</p>
                  : notificationsLoading && notifications.length === 0 ? <p className="px-2 py-3 text-xs text-zinc-600">Loading notifications…</p>
                  : notifications.length === 0 ? <p className="px-2 py-3 text-xs text-zinc-600">You’re all caught up.</p>
                  : notifications.map(item => <button key={item.id} onClick={async () => {
                    setHeaderMenu(null)
                    try {
                      if (!item.read_at) { await markNotificationRead(item.id); setNotifications(rows => rows.map(row => row.id === item.id ? { ...row, read_at: new Date().toISOString() } : row)); setNotificationUnread(count => Math.max(0, count - 1)) }
                      const project = projects.find(row => row.id === item.project_id)
                      if (project) { await loadProject(project); setPage(item.type.includes('production') || item.type.includes('deployment') ? 'kubernetes' : 'overview') }
                      else if (item.approval_id) setPage('kubernetes')
                    } catch (err) { setNotificationsError(err instanceof Error ? err.message : 'Could not open notification.') }
                  }} className={`block w-full border-b border-zinc-100 px-2 py-2 text-left hover:bg-violet-50 ${item.read_at ? 'bg-white' : 'bg-violet-50/70'}`}>
                    <span className="block text-xs font-semibold text-zinc-900">{item.title}</span>
                    <span className="mt-0.5 block text-[11px] leading-4 text-zinc-700">{item.message}</span>
                    <span className="mt-1 block text-[10px] text-zinc-500">{item.created_at ? new Date(item.created_at).toLocaleString() : 'Time unavailable'}</span>
                  </button>)}
              </div>}
            </div>
            {selected && (
              <span className="project-context-pill rounded border border-zinc-700 bg-zinc-800 px-3 py-1 text-xs text-zinc-300">
                {selected.repository_name}
              </span>
            )}
            {selected && (
              <div className="relative header-menu">
                <button type="button" aria-expanded={headerMenu === 'project'} aria-controls="project-actions-menu" onClick={() => setHeaderMenu(current => current === 'project' ? null : 'project')} className="cursor-pointer rounded border border-zinc-700 px-3 py-1.5 text-xs font-medium text-zinc-300">Project actions</button>
                {headerMenu === 'project' && <div id="project-actions-menu" role="menu" aria-label="Project actions" className="header-menu-panel absolute right-0 mt-2 flex min-w-48 flex-col gap-1 rounded border border-zinc-700 bg-white p-2 shadow-lg">
                <button className="rounded border border-zinc-700 px-2 py-1 text-[11px] text-zinc-300 hover:bg-zinc-800" onClick={async () => {
                  setHeaderMenu(null)
                  if (!window.confirm('Clear the cloned repository and temporary deployment copies? Analysis results, generated files, deployment history, and Kubernetes resources will remain.')) return
                  setError(null)
                  try { const result = await clearProjectWorkspace(selected.id); window.alert(result.message); }
                  catch (err) { setError(err instanceof Error ? err.message : 'Workspace cleanup failed') }
                }}>Clear Repository Files</button>
                <button className="rounded border border-amber-800 px-2 py-1 text-[11px] text-amber-300 hover:bg-amber-950/30" onClick={async () => {
                  setHeaderMenu(null)
                  const owned = deployments.filter(d => ['remote_staging', 'staging'].includes(d.deployment_type) && ['SUCCEEDED', 'healthy', 'staging_healthy', 'FAILED', 'failed'].includes(d.status))
                  if (!owned.length) { setError('No safely identifiable completed staging deployment is available to undeploy.'); return }
                  const inventory = owned.map(d => {
                    const details = (d.details ?? {}) as { namespace?: string }
                    return `#${d.id} · namespace ${details.namespace ?? 'unknown'}`
                  }).join('\n')
                  if (!window.confirm(`Remove these application resources?\n${inventory}\n\nDeployments, services, ingress, configuration, and access bindings will be removed. Persistent volume claims and their data will be preserved. Remote cleanup may remain queued until the worker reports completion.`)) return
                  setError(null)
                  try {
                    const results = []
                    for (const deployment of owned) results.push(await cleanupDeployment(selected.id, deployment.id))
                    window.alert(results.map(r => r.message).join('\n'))
                    await loadProject(selected)
                  } catch (err) { setError(err instanceof Error ? err.message : 'Undeploy did not complete') }
                }}>Undeploy Application</button>
                <button className="rounded border border-red-900 px-2 py-1 text-[11px] text-red-300 hover:bg-red-950/30" onClick={() => { setHeaderMenu(null); setProjectDeleteResult(null); setProjectDeleteSucceeded(false); setShowDeleteProject(true) }}>Delete Project</button>
                </div>}
              </div>
            )}
            {selected && files.length > 0 && !stagingForCurrentAnalysis && (
              <>
                <button
                  onClick={() => { setHeaderMenu(null); setPage('kubernetes'); onDeployStaging() }}
                  disabled={deploying || busy || stagingIsActive}
                  className="rounded bg-sky-700 px-3 py-1 text-xs font-medium text-white hover:bg-sky-600 disabled:opacity-50"
                >
                  {deploying ? 'Deploying…' : 'Deploy Staging'}
                </button>
              </>
            )}
          </div>
        </header>

        {/* Page content */}
        <main className="flex-1 overflow-y-auto p-6">
          {error && page !== 'assistant' && (
            <div className="mb-4 rounded border border-red-700/50 bg-red-950/40 px-4 py-3 text-sm text-red-300">
              <span className="font-semibold">Action needed: </span>{friendlyError(error)}
              <button onClick={() => setError(null)} className="ml-3 text-red-500 hover:text-red-300">✕</button>
            </div>
          )}

          {/* ── OVERVIEW ── */}
          {page === 'overview' && (
            <div className="dashboard-page">
              <section className="dashboard-hero">
                <div className="hero-copy">
                  <div className="eyebrow"><span className="hero-dot" />ENGINEERING WORKSPACE</div>
                  <h1>{new Date().getHours() < 12 ? 'Good morning' : new Date().getHours() < 18 ? 'Good afternoon' : 'Good evening'}. Here's your engineering overview.</h1>
                  <p>Repository health, delivery activity, and deployment status from your connected CodeDeck projects.</p>
                  {selected && <div className="hero-context"><span className="context-label">ACTIVE PROJECT</span><strong>{selected.repository_name}</strong><span className="context-divider">/</span><span>{selectedDisplayStatus}</span></div>}
                </div>
                <div className="hero-actions">
                  {selected && <button onClick={() => setPage('repository')} className="hero-secondary">Repository details <span>↗</span></button>}
                  <button onClick={() => setPage('assistant')} disabled={!selected} className="hero-primary">Ask CodeDeck <span>↗</span></button>
                </div>
              </section>

              <section className="dashboard-metrics" aria-label="Workspace metrics">
                <article className="metric-card"><div className="metric-top"><span className="metric-symbol">⌂</span><span className="metric-caption">PORTFOLIO</span></div><div className="metric-value">{projects.length}</div><div className="metric-label">Connected projects</div></article>
                <article className="metric-card"><div className="metric-top"><span className="metric-symbol indigo">⌘</span><span className="metric-caption">SELECTED PROJECT</span></div><div className="metric-value metric-word">{selectedDisplayStatus}</div><div className="metric-label">Repository status</div></article>
                <article className="metric-card"><div className="metric-top"><span className="metric-symbol cyan">◇</span><span className="metric-caption">LATEST SCAN</span></div><div className="metric-value">{repositoryIntel?.vulnerability_analysis?.status === 'available' ? repositoryIntel.vulnerability_analysis.vulnerability_count : '—'}</div><div className="metric-label">Advisories · selected repo</div></article>
                <article className="metric-card"><div className="metric-top"><span className="metric-symbol green">⇧</span><span className="metric-caption">DELIVERY</span></div><div className="metric-value">{deployments.filter(item => ['QUEUED', 'RUNNING', 'BUILDING', 'DEPLOYING', 'VERIFYING'].includes(item.status)).length}</div><div className="metric-label">Active project operations</div></article>
              </section>

              <div className="dashboard-grid">
                <section className="dashboard-panel project-panel">
                  <div className="panel-heading"><div><h2>Projects</h2><p>Repositories connected to this workspace</p></div><span className="panel-count">{projects.length}</span></div>
                  <form onSubmit={onAnalyze} className="connect-form">
                    <input type="url" required value={url} onChange={e => setUrl(e.target.value)} placeholder="Connect a GitHub repository URL" aria-label="GitHub repository URL" />
                    <button type="submit" disabled={busy}>{busy ? 'Analyzing…' : 'Connect repository'}</button>
                  </form>
                  {projects.length > 0 ? <div className="project-list">{projects.slice(0, 8).map(project => (
                    <button key={project.id} onClick={() => loadProject(project, true).catch(err => setError(String(err.message || err)))} className={`project-row ${selected?.id === project.id ? 'selected' : ''}`}>
                      <span className="project-avatar" aria-hidden="true">{project.repository_name.slice(0, 1).toUpperCase()}</span>
                      <span className="project-main"><strong>{project.repository_name}</strong><small>{project.repository_url.replace(/^https?:\/\//, '')}</small></span>
                      <span className={`project-status ${(selected?.id === project.id ? selectedDisplayStatus : project.status.replaceAll('_', ' ')) === 'release approved by manager' || project.status === 'ready' || project.status === 'staging_healthy' || project.status === 'production_healthy' ? 'healthy' : project.status === 'failed' || project.status === 'production_failed' ? 'failed' : ''}`}><i />{selected?.id === project.id ? selectedDisplayStatus : project.status === 'release_approved' ? 'release approved by manager' : project.status === 'production_healthy' ? 'in production' : project.status.replaceAll('_', ' ')}</span>
                      <span className="project-date">{project.created_at ? new Date(project.created_at).toLocaleDateString() : '—'}</span>
                      <span className="project-arrow">›</span>
                    </button>
                  ))}</div> : <div className="dashboard-empty"><span>⌘</span><strong>No repositories connected</strong><p>Connect a repository to start analysis and delivery.</p></div>}
                  {projects.length > 8 && <button className="panel-link" onClick={() => { setHeaderMenu('search'); setProjectSearch('') }}>Search all projects <span>→</span></button>}
                </section>

                <section className="dashboard-panel health-panel">
                  <div className="panel-heading"><div><h2>Repository health</h2><p>{selected?.repository_name ?? 'Select a project to view current findings'}</p></div>{selected && <button className="panel-link" onClick={() => setPage('repository')}>Open <span>↗</span></button>}</div>
                  {selected && analysis ? <div className="health-content">
                    <div className="health-score"><div className="score-ring"><span>{analysis.security_score ?? '—'}</span><small>/100</small></div><div><strong>Security score</strong><p>From the latest persisted repository scan</p></div></div>
                    <div className="health-row"><span>Framework</span><strong>{analysis.framework ?? 'Not detected'}</strong></div>
                    <div className="health-row"><span>Dependency scan</span><strong className={repositoryIntel?.vulnerability_analysis?.status === 'available' ? 'positive' : 'neutral'}>{repositoryIntel?.vulnerability_analysis?.status === 'available' ? `${repositoryIntel.vulnerability_analysis.vulnerability_count} advisory matches` : 'Unavailable'}</strong></div>
                  </div> : <div className="dashboard-empty compact"><strong>Repository data not loaded</strong><p>Open a connected project to see analysis-backed health details.</p></div>}
                </section>

                <section className="dashboard-panel delivery-panel">
                  <div className="panel-heading"><div><h2>Delivery activity</h2><p>Persisted deployments and worker jobs for the selected project</p></div>{selected && <button className="panel-link" onClick={() => setPage('kubernetes')}>Deployments <span>→</span></button>}</div>
                  {deployments.length > 0 ? <div className="delivery-list">{deployments.slice(0, 5).map((deployment, index) => <div className="delivery-row" key={deployment.id}>
                    <span className={`delivery-marker ${['SUCCEEDED', 'healthy', 'staging_healthy', 'production_healthy'].includes(deployment.status) ? 'success' : deployment.status === 'FAILED' || deployment.status === 'failed' ? 'failure' : 'in-progress'}`}>{['SUCCEEDED', 'healthy', 'staging_healthy', 'production_healthy'].includes(deployment.status) ? '✓' : deployment.status === 'FAILED' || deployment.status === 'failed' ? '!' : '·'}</span>
                    {index < Math.min(deployments.length, 5) - 1 && <span className="delivery-line" />}
                    <div className="delivery-detail"><div><strong>{deployment.deployment_type.replaceAll('_', ' ')}</strong><span className="delivery-status">{deployment.status}</span></div><small>{deployment.created_at ? new Date(deployment.created_at).toLocaleString() : 'Timestamp unavailable'}</small></div>
                  </div>)}</div> : <div className="dashboard-empty compact"><strong>No delivery activity recorded</strong><p>Deployment history will appear here after a project has a recorded operation.</p></div>}
                </section>

                <section className="dashboard-panel pipeline-panel">
                  <div className="panel-heading"><div><h2>Analysis pipeline</h2><p>{selected ? `Latest persisted stage state · ${selected.repository_name}` : 'Select a project to view stage results'}</p></div></div>
                  {selected ? <div className="pipeline-list">{PIPELINE_STEPS.map(name => {
                    const step = pipelineMap[name]
                    const status = step?.status ?? 'pending'
                    return <div key={name} className="pipeline-row"><span className={`pipeline-icon ${status}`}>{stepIcon(status)}</span><div className="pipeline-main"><div><strong>{name}</strong><span className={`pipeline-status ${status}`}>{status}</span></div>{step?.result && <small>{step.result}</small>}{step?.error && <small className="pipeline-error">{friendlyError(step.error)}</small>}</div></div>
                  })}</div> : <div className="dashboard-empty compact"><strong>No project selected</strong><p>Choose a repository to inspect its analysis progress.</p></div>}
                </section>
              </div>
            </div>
          )}

          {page === 'monitoring' && (
            <div className="space-y-6 max-w-[90rem]">
              <div className="flex flex-wrap items-end justify-between gap-4">
                <div>
              <SectionTitle>Application health</SectionTitle>
                  <p className="text-[11px] text-zinc-500">Health for CodeDeck deployments: rollout readiness, pods, restarts, resource use and alerts. Repository file activity is shown separately from Kubernetes health.</p>
                </div>
                <div className="flex flex-wrap gap-2">
                  <label className="text-[10px] text-zinc-500">Project
                    <select value={monitoringProjectFilter} onChange={e => { setMonitoringProjectFilter(e.target.value); setMonitoringDeploymentFilter('all') }} className="ml-2 rounded border border-zinc-700 bg-zinc-900 px-2 py-1.5 text-xs text-zinc-200">
                      <option value="all">All projects</option>
                      {projects.map(project => <option key={project.id} value={project.id}>{project.repository_name}</option>)}
                    </select>
                  </label>
                  <label className="text-[10px] text-zinc-500">Deployment
                    <select value={monitoringDeploymentFilter} onChange={e => setMonitoringDeploymentFilter(e.target.value)} className="ml-2 max-w-48 rounded border border-zinc-700 bg-zinc-900 px-2 py-1.5 text-xs text-zinc-200">
                      <option value="all">All deployments</option>
                      {(monitoringData?.deployment_events ?? []).map(deployment => <option key={deployment.id} value={deployment.id}>#{deployment.id} · {deployment.environment} · {deployment.status}</option>)}
                    </select>
                  </label>
                  <label className="text-[10px] text-zinc-500">Time
                    <select value={monitoringTimeFilter} onChange={e => setMonitoringTimeFilter(e.target.value)} className="ml-2 rounded border border-zinc-700 bg-zinc-900 px-2 py-1.5 text-xs text-zinc-200">
                      <option value="1h">Last hour</option><option value="24h">Last 24 hours</option><option value="7d">Last 7 days</option><option value="all">All time</option>
                    </select>
                  </label>
                  <button onClick={() => void loadMonitoring()} className="rounded border border-zinc-700 px-3 py-1.5 text-xs text-zinc-300 hover:bg-zinc-800">{monitoringLoading ? 'Refreshing…' : 'Refresh'}</button>
                </div>
              </div>

              {monitoringError && <div className="rounded border border-red-800/60 bg-red-950/30 px-4 py-3 text-xs text-red-300">{monitoringError}</div>}
              {monitoringData && (
                <>
                  <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
                    {Object.entries(monitoringData.system_health).map(([name, health]) => (
                      <div key={name} className="rounded border border-zinc-800 bg-zinc-900/60 p-3">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[10px] uppercase tracking-widest text-zinc-500">{name.replace('_', ' ')}</span>
                          <span className={`rounded border px-1.5 py-0.5 text-[9px] uppercase ${health.status === 'available' ? 'border-emerald-800 text-emerald-300' : health.status === 'not_required' ? 'border-zinc-700 text-zinc-400' : 'border-amber-800 text-amber-300'}`}>{health.status}</span>
                        </div>
                        <div className="mt-2 text-[10px] text-zinc-400">{health.message}</div>
                        {health.sampled_at && <div className="mt-1 text-[9px] text-zinc-600">Sample: {formatWorkflowTime(health.sampled_at)}</div>}
                      </div>
                    ))}
                    <div className="rounded border border-zinc-800 bg-zinc-900/60 p-3">
                      <div className="flex items-center justify-between gap-2"><span className="text-[10px] uppercase tracking-widest text-zinc-500">Monitoring service</span><span className={`rounded border px-1.5 py-0.5 text-[9px] uppercase ${monitoringData.monitoring_service.status === 'available' ? 'border-emerald-800 text-emerald-300' : 'border-amber-800 text-amber-300'}`}>{monitoringData.monitoring_service.status}</span></div>
                      <div className="mt-2 text-[10px] text-zinc-400">Watchdog {monitoringData.monitoring_service.worker_workspace_monitoring?.observer_running ? 'running on EC2 workspace host' : monitoringData.monitoring_service.observer_running ? 'running' : 'waiting for EC2 workspace host'} · {monitoringData.monitoring_service.monitored_project_count} registered project(s)</div>
                      <div className="mt-1 text-[9px] text-zinc-600">Kubernetes mode: {monitoringData.monitoring_service.kubernetes_mode} · Last file event: {formatWorkflowTime(monitoringData.monitoring_service.last_event_at)}</div>
                      {monitoringData.monitoring_service.workspace_message && <div className="mt-2 text-[10px] text-zinc-500">{monitoringData.monitoring_service.workspace_message}</div>}
                      {monitoringData.monitoring_service.worker_workspace_monitoring?.last_error && <div className="mt-2 text-[10px] text-amber-300">EC2 Watchdog: {monitoringData.monitoring_service.worker_workspace_monitoring.last_error}</div>}
                      {monitoringData.monitoring_service.last_error && <div className="mt-2 text-[10px] text-amber-300">{monitoringData.monitoring_service.last_error}</div>}
                    </div>
                  </div>

                  <div className="grid gap-5 xl:grid-cols-2">
                    <section className="rounded border border-zinc-800 bg-zinc-900/40 p-4">
                      <div className="mb-3 flex flex-wrap items-center justify-between gap-3"><SectionTitle>Repository workspace activity</SectionTitle>
                        {(monitoringProjectFilter !== 'all' || selected) && <button disabled={busy} onClick={() => void onManualReanalysis()} className="rounded border border-sky-800 px-3 py-1.5 text-[10px] text-sky-300 hover:bg-sky-950/40 disabled:opacity-50">{busy ? 'Analysis running…' : 'Run fresh analysis'}</button>}
                      </div>
                      <p className="mb-3 text-[10px] text-zinc-600">This is file activity from registered project workspaces, not Kubernetes health. File contents are never stored, and changes do not trigger deployments.</p>
                      {monitoringData.file_activity.length ? <div className="max-h-[28rem] overflow-auto rounded border border-zinc-800">
                        {monitoringData.file_activity.map(event => <div key={event.id} className="grid gap-1 border-b border-zinc-900 px-3 py-2 sm:grid-cols-[7rem_1fr_auto] sm:items-center">
                          <span className="text-[9px] text-zinc-600">{formatWorkflowTime(event.occurred_at)}</span>
                          <div className="min-w-0"><div className="break-all font-mono text-[10px] text-zinc-300">{event.path}</div><div className="mt-0.5 text-[9px] text-zinc-600">{event.summary ?? event.event_type} · {event.workflow_context} · {event.processing_status}</div></div>
                          <span className={`w-fit rounded border px-1.5 py-0.5 text-[9px] uppercase ${event.event_type === 'deleted' ? 'border-red-900 text-red-300' : 'border-zinc-700 text-zinc-400'}`}>{event.event_type}</span>
                        </div>)}
                      </div> : <p className="py-6 text-center text-xs text-zinc-600">No repository events in this time range.</p>}
                    </section>

                    <section className="rounded border border-zinc-800 bg-zinc-900/40 p-4">
                      <SectionTitle>Deployment Rollout Health</SectionTitle>
                      {monitoringData.kubernetes.status !== 'available' && <p className="mb-3 rounded border border-amber-900/50 bg-amber-950/20 p-3 text-xs text-amber-300">{monitoringData.kubernetes.message ?? 'Kubernetes monitoring is unavailable.'}</p>}
                      {!!monitoringData.kubernetes.nodes?.length && <div className="mb-3 flex flex-wrap gap-2">{monitoringData.kubernetes.nodes.map(node => <span key={node.name} className={`rounded border px-2 py-1 text-[9px] ${node.ready ? 'border-emerald-900 text-emerald-300' : 'border-red-900 text-red-300'}`}>Node {node.name}: {node.ready ? 'Ready' : node.reason ?? 'NotReady'}</span>)}</div>}
                      <div className="space-y-2">
                        {monitoringData.kubernetes.deployments.map(deployment => <div key={`${deployment.namespace}/${deployment.name}`} className="rounded border border-zinc-800 p-3">
                          <div className="flex flex-wrap items-center justify-between gap-2 text-xs"><span className="font-mono text-zinc-200">{deployment.namespace}/{deployment.name}</span><span className={`rounded border px-1.5 py-0.5 text-[9px] uppercase ${deployment.status === 'healthy' ? 'border-emerald-800 text-emerald-300' : deployment.status === 'unhealthy' ? 'border-red-800 text-red-300' : 'border-amber-800 text-amber-300'}`}>{deployment.status}</span></div>
                          <div className="mt-2 text-[10px] text-zinc-500">Ready {deployment.ready_replicas}/{deployment.desired_replicas} · Available {deployment.available_replicas} · Updated {deployment.updated_replicas}{deployment.reason ? ` · ${deployment.reason}` : ''}</div>
                        </div>)}
                        {monitoringData.kubernetes.deployments.length === 0 && monitoringData.kubernetes.status === 'available' && <p className="py-3 text-xs text-zinc-600">No monitored Kubernetes deployments in the selected scope.</p>}
                      </div>
                      <SectionTitle>Pods and Autoscaling</SectionTitle>
                      <div className="max-h-72 space-y-2 overflow-auto">
                        {monitoringData.kubernetes.pods.map(pod => <div key={`${pod.namespace}/${pod.name}`} className="flex flex-wrap items-center justify-between gap-2 rounded border border-zinc-800 px-3 py-2 text-[10px]">
                          <span className="min-w-0 break-all font-mono text-zinc-300">{pod.namespace}/{pod.name}</span><span className={pod.ready && !pod.reason ? 'text-emerald-300' : 'text-amber-300'}>{pod.ready ? 'Ready' : pod.reason ?? pod.phase}</span><span className={pod.restart_count >= 3 ? 'text-red-300' : 'text-zinc-500'}>Restarts {pod.restart_count}</span>
                        </div>)}
                        {monitoringData.kubernetes.pods.length === 0 && monitoringData.kubernetes.status === 'available' && <p className="text-xs text-zinc-600">No pods in the selected scope.</p>}
                        {monitoringData.kubernetes.hpas.map(hpa => <div key={`${hpa.namespace}/${hpa.name}`} className="rounded border border-zinc-800 px-3 py-2 text-[10px] text-zinc-400">HPA {hpa.namespace}/{hpa.name} · replicas {hpa.current_replicas}/{hpa.desired_replicas} · range {hpa.min_replicas}–{hpa.max_replicas ?? '—'}</div>)}
                      </div>
                    </section>
                  </div>

                  <div className="grid gap-5 xl:grid-cols-2">
                    <section className="rounded border border-zinc-800 bg-zinc-900/40 p-4">
                      <SectionTitle>Resource Usage</SectionTitle>
                      {monitoringData.kubernetes.metrics.status === 'available' ? <>
                        <div className="mb-3 text-[10px] text-zinc-500">Metrics Server sample: {formatWorkflowTime(monitoringData.kubernetes.metrics.sampled_at)}</div>
                        {monitoringData.kubernetes.metrics.pods.map(metric => <div key={`${metric.namespace}/${metric.name}`} className="flex flex-wrap justify-between gap-2 border-b border-zinc-900 py-2 text-[10px]"><span className="font-mono text-zinc-300">{metric.namespace}/{metric.name}</span><span className="text-zinc-400">CPU {metric.cpu_millicores}m · Memory {formatBytes(metric.memory_bytes)}</span></div>)}
                        {monitoringData.kubernetes.metrics.nodes.map(metric => <div key={metric.name} className="flex flex-wrap justify-between gap-2 border-b border-zinc-900 py-2 text-[10px]"><span className="font-mono text-zinc-300">Node {metric.name}</span><span className="text-zinc-400">CPU {metric.cpu_millicores == null ? 'Not available' : `${metric.cpu_millicores}m`} · Memory {formatBytes(metric.memory_bytes)}</span></div>)}
                        {!monitoringData.kubernetes.metrics.pods.length && !monitoringData.kubernetes.metrics.nodes.length && <p className="text-xs text-zinc-600">Metrics Server returned no usage records for this scope.</p>}
                      </> : <p className="rounded border border-amber-900/50 bg-amber-950/20 p-3 text-xs text-amber-300">{monitoringData.kubernetes.metrics.message || 'Metrics Server is unavailable; no CPU or memory values are reported.'}</p>}
                    </section>

                    <section className="rounded border border-zinc-800 bg-zinc-900/40 p-4">
                      <SectionTitle>Recent Deployment Events</SectionTitle>
                      {monitoringData.deployment_events.length ? <div className="space-y-2">
                        {monitoringData.deployment_events.map(event => <details key={event.id} className="rounded border border-zinc-800 p-3">
                          <summary className="flex cursor-pointer flex-wrap items-center justify-between gap-2 text-[10px]"><span className="text-zinc-300">#{event.id} · {event.environment} · {event.status}</span><span className="text-zinc-600">{formatWorkflowTime(event.created_at)}</span></summary>
                          {event.logs.length > 0 && <TerminalBlock text={event.logs.map(line => `${line.time ?? ''} ${line.message}`.trim()).join('\n')} maxH="8rem" />}
                          {!event.logs.length && <div className="mt-2 text-[10px] text-zinc-600">No persisted log lines for this deployment record.</div>}
                        </details>)}
                      </div> : <p className="text-xs text-zinc-600">No deployment events in the selected time range.</p>}
                    </section>
                  </div>

                  <section className="rounded border border-zinc-800 bg-zinc-900/40 p-4">
                    <SectionTitle>Alert History</SectionTitle>
                    {monitoringData.alerts.length ? <div className="space-y-2">
                      {monitoringData.alerts.map(alert => <div key={alert.id} className="grid gap-2 rounded border border-zinc-800 p-3 sm:grid-cols-[8rem_1fr_auto] sm:items-start">
                        <div className="text-[9px] text-zinc-600">{formatWorkflowTime(alert.last_seen)}</div>
                        <div><div className="text-xs font-semibold text-zinc-200">{alert.title}</div><div className="mt-1 text-[10px] text-zinc-400">{alert.message}</div><div className="mt-1 text-[9px] text-zinc-600">{alert.source} · {alert.occurrence_count} occurrence(s)</div></div>
                        <span className={`w-fit rounded border px-1.5 py-0.5 text-[9px] uppercase ${alert.is_resolved ? 'border-zinc-700 text-zinc-500' : alert.severity === 'critical' ? 'border-red-800 text-red-300' : 'border-amber-800 text-amber-300'}`}>{alert.is_resolved ? 'Resolved' : alert.severity}</span>
                      </div>)}
                    </div> : <p className="text-xs text-zinc-600">No alerts in the selected time range.</p>}
                  </section>
                </>
              )}
            </div>
          )}

          {/* ── REPOSITORY ── */}
          {page === 'repository' && (
            <div className="space-y-6 max-w-3xl">
              <SectionTitle>Repository Details</SectionTitle>
              {!selected ? (
                <p className="text-sm text-zinc-500">No repository loaded. Use Overview to analyze one.</p>
              ) : (
                <>
                  <div className="rounded border border-zinc-800 bg-zinc-900/60 px-4 py-3">
                    <div className="flex items-center justify-between gap-3"><div className="text-[10px] uppercase tracking-widest text-zinc-600">URL</div><button disabled={busy} onClick={() => void onSyncLatestCommit()} className="shrink-0 rounded border border-violet-700 px-2.5 py-1 text-[10px] font-semibold text-violet-200 hover:bg-violet-950/50 disabled:opacity-50">{busy ? 'Syncing…' : 'Sync latest commit'}</button></div>
                    <div className="mt-1 break-all text-xs text-sky-400">{selected.repository_url}</div>
                  </div>
                  {extra.requires_reanalysis === true && <div className="border-l-2 border-amber-400 bg-amber-950/30 px-3 py-2 text-xs text-amber-100">A newer commit was found. Run fresh analysis before staging so generated deployment files match this revision.</div>}
                  {analysis ? (
                    <>
                    <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
                      <Pill label="Language" value={analysis.language} />
                      <Pill label="Framework" value={analysis.framework} />
                      <Pill label="Package Manager" value={analysis.package_manager} />
                      <Pill label="Entry Point" value={analysis.entrypoint} />
                      <Pill label="Port" value={String(extra.port ?? '—')} />
                      <Pill label="Test Command" value={analysis.test_command} />
                      <Pill label="Dockerfile" value={analysis.has_dockerfile ? 'Present' : 'Not found'} />
                      <Pill label="Security Score" value={analysis.security_score != null ? `${analysis.security_score}/100` : null} />
                    </div>
                    </>
                  ) : (
                    <p className="text-sm text-zinc-500">Run analysis to see repository details.</p>
                  )}

                  {(extra.multiservice_notice as string | undefined) && (
                    <div className="rounded border border-sky-700/30 bg-sky-950/30 p-3 text-xs text-sky-300">
                      {String(extra.multiservice_notice)}
                    </div>
                  )}

                  {repositoryIntel?.architecture && (
                    <section className="space-y-3 rounded-lg border border-zinc-200 bg-white p-4">
                      <SectionTitle>Architecture & dependencies</SectionTitle>
                      <ArchitectureGraph graph={repositoryIntel.architecture} repositoryUrl={selected.repository_url} commitId={(extra.repository_snapshot as { commit_id?: string | null } | undefined)?.commit_id} />
                      <div className="border-t border-zinc-100 pt-3">
                        <div className="mb-2 flex items-center justify-between"><h3 className="text-xs font-bold text-zinc-900">Dependency vulnerability check</h3><span className="text-[10px] text-zinc-600">{repositoryIntel.vulnerability_analysis?.checked_at ? `Checked ${new Date(repositoryIntel.vulnerability_analysis.checked_at).toLocaleString()}` : 'Not checked'}</span></div>
                        <p className="mb-2 text-[10px] text-zinc-700">{repositoryIntel.vulnerability_analysis?.message ?? 'Vulnerability information is not available.'}</p>
                        {repositoryIntel.vulnerability_analysis?.status === 'available' && repositoryIntel.vulnerability_analysis.findings.length === 0 && <p className="text-xs font-medium text-emerald-800">No matching advisories were returned for the locked versions.</p>}
                        {repositoryIntel.vulnerability_analysis?.findings.map((finding, index) => <div key={`${finding.id}-${finding.package}-${index}`} className="mb-2 rounded border border-red-200 bg-red-50 p-3">
                          <div className="flex flex-wrap items-center gap-2"><span className="text-xs font-bold text-zinc-950">{finding.package} {finding.installed_version}</span><span className="rounded bg-red-100 px-1.5 py-0.5 text-[10px] font-bold text-red-900">{finding.severity}</span><span className="font-mono text-[10px] text-zinc-800">{finding.id}</span></div>
                          <p className="mt-1 text-[11px] leading-4 text-zinc-800">{finding.description}</p><p className="mt-1 text-[10px] text-zinc-700">Affected range: {finding.vulnerable_range}{finding.fixed_version ? ` · Fixed in ${finding.fixed_version}` : ''}</p>
                          <div className="mt-1 flex flex-wrap gap-2">{finding.references.map(ref => <a key={ref} href={ref} target="_blank" rel="noreferrer" className="text-[10px] font-semibold text-violet-900 underline">Advisory reference</a>)}</div>
                        </div>)}
                        {repositoryIntel.vulnerability_analysis?.status !== 'available' && <p role="status" className="rounded bg-amber-50 p-2 text-[10px] text-amber-950">No vulnerability conclusion is available. Check connectivity and supported lockfiles, then rerun repository analysis.</p>}
                        {repositoryIntel.outdated_dependencies && repositoryIntel.outdated_dependencies.length > 0 && <details className="mt-2"><summary className="cursor-pointer text-xs font-semibold text-zinc-900">Exact dependency pins differ from the resolved versions ({repositoryIntel.outdated_dependencies.length})</summary><ul className="mt-2 list-disc space-y-1 pl-5 text-[10px] text-zinc-800">{repositoryIntel.outdated_dependencies.map((item, index) => <li key={`${item.package}-${index}`}>{item.package}: declared {item.declared_version}, resolved {item.installed_version} · {item.manifest}</li>)}</ul></details>}
                      </div>
                    </section>
                  )}

                  {repositoryIntel?.quality_findings && repositoryIntel.quality_findings.length > 0 && (
                    <section className="rounded-lg border border-zinc-200 bg-white p-4">
                      <SectionTitle>Code quality · static evidence</SectionTitle>
                      <div className="space-y-2">{repositoryIntel.quality_findings.slice(0, 40).map((finding, index) => <div key={`${finding.path}-${finding.line}-${index}`} className="rounded border border-zinc-200 p-3">
                        <div className="flex flex-wrap items-center gap-2"><span className="text-xs font-semibold text-zinc-950">{finding.title}</span><span className="rounded bg-violet-100 px-1.5 py-0.5 text-[9px] font-semibold uppercase text-violet-950">{finding.priority}</span><a href={`${selected.repository_url.replace(/\.git$/, '').replace(/\/$/, '')}/blob/${(extra.repository_snapshot as { commit_id?: string } | undefined)?.commit_id || 'HEAD'}/${finding.path}#L${finding.line}`} target="_blank" rel="noreferrer" className="font-mono text-[10px] font-semibold text-violet-950 underline">{finding.path}:{finding.line}</a></div>
                        <p className="mt-1 text-[10px] text-zinc-800">Verified measurement: {finding.evidence}</p><p className="mt-1 text-[10px] text-zinc-700">Suggestion: {finding.suggestion}</p>
                      </div>)}</div>
                    </section>
                  )}

                  {repositoryIntel?.impact_analysis && (
                    <section className="rounded-lg border border-zinc-200 bg-white p-4">
                      <SectionTitle>Change impact</SectionTitle>
                      <p className="mb-2 text-[10px] text-zinc-700">{repositoryIntel.impact_analysis.evidence}</p>
                      {repositoryIntel.impact_analysis.status === 'available' ? <>
                        <div className="mb-2 flex flex-wrap gap-2 text-[10px] text-zinc-800"><span>{repositoryIntel.impact_analysis.changed_files.length} changed file(s)</span><span>·</span><span>{repositoryIntel.impact_analysis.affected_modules.length} affected module(s)</span></div>
                        <ul className="mb-3 max-h-40 overflow-auto rounded bg-zinc-50 p-2 font-mono text-[10px] text-zinc-900">{repositoryIntel.impact_analysis.changed_files.map(path => <li key={path}>{path}</li>)}</ul>
                        {repositoryIntel.impact_analysis.risks.map((risk, index) => <p key={index} className="mb-1 text-[10px] text-amber-950">{risk.category} · {risk.confidence}: {risk.message}</p>)}
                        <p className="mt-2 text-[10px] text-zinc-800">Suggested validation: {repositoryIntel.impact_analysis.recommended_tests.join(', ')}</p>
                      </> : <p className="rounded bg-zinc-50 p-2 text-[10px] text-zinc-700">Only the current repository snapshot is available for this project; no change impact is inferred.</p>}
                    </section>
                  )}

                  {files.length > 0 && (
                    <>
                      <SectionTitle>Generated Files</SectionTitle>
                      <div className="flex gap-3">
                        <ul className="w-36 shrink-0 space-y-1">
                          {files.map(f => (
                            <li key={f.filename}>
                              <button
                                onClick={() => setSelectedFile(f.filename)}
                                className={`w-full rounded px-2 py-1 text-left text-xs transition ${
                                  selectedFile === f.filename ? 'bg-sky-900/40 text-sky-300' : 'text-zinc-500 hover:bg-zinc-800 hover:text-zinc-300'
                                }`}
                              >
                                {f.filename}
                              </button>
                            </li>
                          ))}
                        </ul>
                        <TerminalBlock text={files.find(f => f.filename === selectedFile)?.content ?? ''} maxH="24rem" />
                      </div>
                    </>
                  )}
                </>
              )}
            </div>
          )}

          {/* ── AI ASSISTANT ── */}
          {page === 'assistant' && (
            <div className="flex h-full max-h-[calc(100vh-8rem)] flex-col gap-4 max-w-3xl">
              <SectionTitle>CodeDeck AI Assistant</SectionTitle>
              {!selected ? (
                <p className="text-sm text-zinc-500">Load a repository first.</p>
              ) : (
                <>
                  <div className="text-xs text-zinc-500">
                    Ask questions grounded in the indexed repository. Answers cite retrieved source files.
                  </div>

                  <form onSubmit={onAsk} className="flex gap-2">
                    <input
                      type="text"
                      value={question}
                      onChange={e => setQuestion(e.target.value)}
                      placeholder="Where is authentication implemented?"
                      className="flex-1 rounded border border-zinc-700 bg-zinc-900 px-4 py-2.5 text-sm text-zinc-200 placeholder-zinc-600 outline-none focus:border-sky-500"
                    />
                    <button
                      type="submit"
                      disabled={askingQuestion}
                      className="rounded bg-sky-700 px-5 py-2.5 text-sm font-medium text-white hover:bg-sky-600 disabled:opacity-50"
                    >
                      {askingQuestion ? 'Searching…' : 'Ask'}
                    </button>
                  </form>
                  {askingQuestion && <div role="status" className="flex items-center gap-2 text-xs text-zinc-400"><span className="h-3 w-3 animate-spin rounded-full border-2 border-zinc-700 border-t-violet-400" />Searching…</div>}
                  {assistantError && <div role="alert" className="rounded border border-red-900/60 bg-red-950/30 px-3 py-2 text-xs text-red-300">{friendlyError(assistantError)}</div>}

                  {/* Quick questions */}
                  <div className="flex flex-wrap gap-2">
                    {[
                      'What framework does this project use?',
                      'What is the application entry point?',
                      'What database is being used?',
                      'What port does the application use?',
                      'How is the project structured?',
                    ].map(q => (
                      <button
                        key={q}
                        onClick={() => setQuestion(q)}
                        className="rounded border border-zinc-700 bg-zinc-900 px-2.5 py-1 text-xs text-zinc-400 hover:border-sky-700 hover:text-sky-300"
                      >
                        {q}
                      </button>
                    ))}
                  </div>

                  {qaConversation.length > 1 && <div className="max-h-48 space-y-2 overflow-y-auto">{qaConversation.slice(0, -1).map((turn, index) => <details key={`${index}-${turn.question}`} className="rounded border border-zinc-200 bg-white p-3"><summary className="cursor-pointer text-xs font-semibold text-zinc-900">{turn.question}</summary><div className="mt-2 text-xs text-zinc-800"><FormattedText text={turn.answer} /></div><div className="mt-2 flex flex-wrap gap-2">{turn.sources.map(source => <a key={`${source.path}-${source.line_start}`} href={`${selected.repository_url.replace(/\.git$/, '').replace(/\/$/, '')}/blob/${(extra.repository_snapshot as { commit_id?: string } | undefined)?.commit_id || 'HEAD'}/${source.path}#L${source.line_start}`} target="_blank" rel="noreferrer" className="font-mono text-[10px] text-violet-900 underline">{source.path}:{source.line_start}</a>)}</div></details>)}</div>}

                  {qaResult && (
                    <div className="flex flex-1 gap-4 overflow-hidden">
                      <div className="flex-1 overflow-y-auto space-y-3">
                        <div className="rounded border border-zinc-700 bg-zinc-900/60 p-4">
                          <div className="flex items-center justify-between mb-2">
                            <div className="text-[10px] uppercase tracking-widest text-zinc-500 font-semibold">Answer</div>
                            {qaResult.provider && (
                              <span className="rounded bg-sky-950/80 border border-sky-800/60 px-2 py-0.5 text-[10px] text-sky-300 font-mono">
                                Engine: {qaResult.provider}
                              </span>
                            )}
                          </div>
                          <div className="mb-3 text-[10px] text-zinc-500">
                            Retrieval: {qaResult.retrieval_method ?? 'unknown'} · {qaResult.retrieval_count ?? qaResult.sources.length} sources · {qaResult.retrieval_latency_ms == null ? 'latency unavailable' : `${qaResult.retrieval_latency_ms.toFixed(1)} ms`}
                          </div>
                          <FormattedText text={qaResult.answer} />
                        </div>
                        {qaResult.sources.length > 0 && (
                          <div className="rounded border border-zinc-700 bg-zinc-900/60 p-4">
                            <div className="text-[10px] uppercase tracking-widest text-zinc-600 mb-3">Retrieved Evidence</div>
                            <div className="space-y-3">
                              {qaResult.sources.map(src => (
                                <div key={`${src.path}-${src.line_start}`} className="text-xs">
                                  <div className="font-mono text-sky-400">
                                    {src.path}:{src.line_start}–{src.line_end}
                                    <span className="ml-2 text-zinc-600">score {src.score.toFixed(2)}</span>
                                  </div>
                                  <p className="mt-1 text-zinc-400 leading-relaxed">{src.snippet}</p>
                                </div>
                              ))}
                            </div>
                          </div>
                        )}
                      </div>
                    </div>
                  )}
                </>
              )}
            </div>
          )}

          {/* ── REPOSITORY INTELLIGENCE ── */}
          {/* ── DOCKER ── */}
          {page === 'docker' && (
            <div className="space-y-6 max-w-3xl">
              <SectionTitle>Docker</SectionTitle>
              {!selected || !analysis ? (
                <p className="text-sm text-zinc-500">Analyze a repository first.</p>
              ) : (
                <>
                  <div className="grid grid-cols-2 gap-3">
                    <Pill label="Dockerfile" value={analysis.has_dockerfile ? 'Present in repo' : 'Generated'} />
                    <Pill label="Application Port" value={String(extra.port ?? '—')} />
                    <Pill label="Framework" value={analysis.framework} />
                    <Pill label="Entry Point" value={analysis.entrypoint} />
                  </div>

                  {dockerResult && (
                    <div className="rounded border border-zinc-700 bg-zinc-900/60 p-4">
                      <div className="text-[10px] uppercase tracking-widest text-zinc-600 mb-2">Docker Generation</div>
                      <div className="text-xs text-zinc-300">{dockerResult.message}</div>
                    </div>
                  )}

                  {files.find(f => f.filename === 'Dockerfile') && (
                    <>
                      <div className="text-[10px] uppercase tracking-widest text-zinc-600">Dockerfile</div>
                      <TerminalBlock text={files.find(f => f.filename === 'Dockerfile')!.content} maxH="18rem" />
                    </>
                  )}

                  {/* Build status from deployments */}
                  {latestDeployment && (
                    <div className="rounded border border-zinc-700 bg-zinc-900/60 px-4 py-3 text-xs">
                      <div className="text-[10px] uppercase tracking-widest text-zinc-600 mb-2">Last Build / Deploy</div>
                      <div className="flex gap-4">
                        <span className={latestDeployment.status === 'healthy' ? 'text-emerald-400' : latestDeployment.status === 'failed' ? 'text-red-400' : 'text-yellow-400'}>
                          {latestDeployment.status}
                        </span>
                        <span className="text-zinc-500">{latestDeployment.environment} / {latestDeployment.version}</span>
                        {latestDeploymentImage && <span className="font-mono text-zinc-400">{latestDeploymentImage}</span>}
                      </div>
                    </div>
                  )}

                  <button
                    onClick={() => { setPage('kubernetes'); onDeployStaging() }}
                    disabled={deploying || busy || files.length === 0}
                    className="rounded bg-sky-700 px-4 py-2 text-xs font-medium text-white hover:bg-sky-600 disabled:opacity-50"
                  >
                    {deploying ? 'Building & Deploying…' : 'Build & Deploy to Staging'}
                  </button>
                </>
              )}
            </div>
          )}

          {/* ── KUBERNETES ── */}
          {page === 'kubernetes' && (
            <div className="space-y-6 max-w-3xl">
              <SectionTitle>Deploy application</SectionTitle>
              {!selected ? (
                <p className="text-sm text-zinc-500">Load a repository first.</p>
              ) : (
                <>
                  <div className="rounded border border-zinc-800 bg-zinc-900/50 p-4">
                    <div className="mb-3 text-[10px] uppercase tracking-widest text-zinc-500">Infrastructure</div>
                    <div className="grid gap-3 sm:grid-cols-3">
                      <Pill label="Deployment Target" value="AWS EC2 / K3s" />
                      <Pill label="EC2 Worker" value={systemStatus?.worker?.online ? 'Connected' : 'Offline'} />
                      <Pill label="K3s Node" value={systemStatus?.worker?.details?.node_status ? String(systemStatus.worker.details.node_status) : 'Waiting for worker health'} />
                    </div>
                    <div className="mt-2 text-[11px] text-zinc-500">
                      {systemStatus?.worker?.message ?? 'Worker status unavailable'}
                      {systemStatus?.worker?.last_seen && ` · Last heartbeat ${new Date(systemStatus.worker.last_seen).toLocaleString()}`}
                    </div>
                  </div>
                  {/* Pipeline steps for K8s */}
                  {(['Docker', 'Kubernetes', 'Staging'] as const).map(name => {
                    const step = pipelineMap[name]
                    const s = step?.status ?? 'pending'
                    return (
                      <div key={name} className="flex items-center gap-3 rounded border border-zinc-800 px-4 py-3 text-xs">
                        <span className={`font-bold text-base ${statusColor(s)}`}>{stepIcon(s)}</span>
                        <div className="flex-1">
                          <div className="flex justify-between">
                            <span className="text-zinc-200">{name}</span>
                            <span className={`rounded border px-1.5 py-0.5 text-[10px] ${statusBg(s)}`}>{s}</span>
                          </div>
                          {step?.result && <div className="mt-0.5 text-zinc-500">{step.result}</div>}
                          {step?.error && <div className="mt-0.5 text-red-400">{friendlyError(step.error)}</div>}
                        </div>
                      </div>
                    )
                  })}

                  {canRequestManagerApproval && (
                    <div className="rounded border border-sky-800/40 bg-sky-950/20 p-4">
                      <div className="text-sm font-semibold text-sky-200">Staging is ready for manager review</div>
                      <p className="mt-1 text-xs text-zinc-400">Request approval beside the deployed application below. Production remains gated until the manager decides in the mobile app.</p>
                    </div>
                  )}
                  {awaitingManagerApproval && (
                    <div className="rounded border border-amber-800/40 bg-amber-950/20 p-4">
                      <div className="text-sm font-semibold text-amber-200">Awaiting manager approval</div>
                      <p className="mt-1 text-xs text-zinc-400">The release is in the manager mobile inbox. Production cannot start until it is approved.</p>
                    </div>
                  )}
                  {releaseApproved && (
                    <div className="rounded border border-violet-800/40 bg-violet-950/20 p-4">
                      <div className="text-sm font-semibold text-violet-200">Release approved by manager</div>
                      <p className="mt-1 text-xs text-zinc-400">The approved staging image is ready for a deliberate production promotion.</p>
                    </div>
                  )}
                  {latestApproval && ['Production Deploying', 'Production Healthy', 'Failed', 'Rolled Back'].includes(latestApproval.status) && (
                    <div className="rounded border border-zinc-700 bg-zinc-900/60 px-4 py-3 text-xs">
                      <span className="font-semibold text-zinc-100">Release status: {latestApproval.status}</span>
                      {latestApproval.status === 'Production Deploying' && <span className="ml-2 text-zinc-400">Production rollout is in progress.</span>}
                    </div>
                  )}

                  {Boolean(analysis?.is_multiservice || analysis?.analysis_result?.is_multiservice) && (
                    <div className="rounded border border-sky-800/40 bg-sky-950/20 p-3 text-xs flex items-start gap-2.5">
                      <div className="shrink-0 mt-0.5 text-sky-400 font-bold">ℹ</div>
                      <div>
                        <div className="font-medium text-sky-300">Multi-Service Architecture Detected</div>
                        <p className="text-zinc-400 text-[11px] mt-0.5 leading-relaxed">
                          This project includes both backend and frontend components ({detectedServices}).
                          CodeDeck containerizes and deploys the core <strong>{analysis?.framework || 'backend'}</strong> service to Kubernetes.
                          The live API, health probes, and documentation are accessible below.
                        </p>
                      </div>
                    </div>
                  )}

                  {deploymentContract && (
                    <div className={`rounded border p-4 text-xs ${
                      deploymentContract.status === 'ready'
                        ? 'border-emerald-700/30 bg-emerald-950/20'
                        : deploymentContract.status === 'blocked'
                          ? 'border-red-700/30 bg-red-950/20'
                          : 'border-amber-700/30 bg-amber-950/20'
                    }`}>
                      <div className="flex items-center justify-between gap-3">
                        <div className="text-[10px] uppercase tracking-widest text-zinc-500">Deployment Contract</div>
                        <span className={`rounded border px-2 py-0.5 text-[10px] font-semibold uppercase ${
                          deploymentContract.status === 'ready' ? 'border-emerald-500/30 text-emerald-400' :
                          deploymentContract.status === 'blocked' ? 'border-red-500/30 text-red-400' : 'border-amber-500/30 text-amber-400'
                        }`}>{deploymentContract.status}</span>
                      </div>
                      <p className="mt-2 text-zinc-300">{deploymentContract.summary}</p>
                      <div className="mt-3 grid gap-2 md:grid-cols-2">
                        {deploymentContract.checks?.map(check => (
                          <div key={check.name} className="rounded border border-zinc-800 bg-zinc-950/40 px-3 py-2">
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-medium text-zinc-200">{check.name}</span>
                              <span className={check.status === 'passed' ? 'text-emerald-400' : check.status === 'blocked' ? 'text-red-400' : 'text-amber-400'}>{check.status}</span>
                            </div>
                            <p className="mt-1 text-[11px] leading-relaxed text-zinc-500">{check.message}</p>
                          </div>
                        ))}
                      </div>
                      <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-zinc-500">
                        <span>Target: {deploymentContract.target}</span>
                        {deploymentContract.entrypoint && <span>Entrypoint: {deploymentContract.entrypoint}</span>}
                        <span>{deploymentContract.preview_path ? `Preview: ${deploymentContract.preview_path}` : 'Public staging URL is assigned after deployment'}</span>
                      </div>
                    </div>
                  )}

                  {/* Deploy controls */}
                  <div className="flex flex-wrap gap-3 items-center">
                    {!stagingForCurrentAnalysis && <button
                      onClick={onDeployStaging}
                      disabled={deploying || cancelingStaging || busy || files.length === 0 || stagingIsActive}
                      className="rounded bg-sky-700 px-4 py-2 text-xs font-medium text-white hover:bg-sky-600 disabled:opacity-50 transition-colors"
                    >
                      {deploying ? 'Deploying Staging…' : 'Deploy Staging'}
                    </button>}
                    {stagingIsActive && (
                      <button
                        onClick={onCancelStaging}
                        disabled={cancelingStaging || selected.status === 'staging_cancel_requested'}
                        className="rounded border border-red-700/70 bg-red-950/30 px-4 py-2 text-xs font-medium text-red-300 hover:bg-red-900/40 disabled:opacity-50 transition-colors"
                      >
                        {cancelingStaging || selected.status === 'staging_cancel_requested' ? 'Canceling Staging…' : 'Cancel Staging'}
                      </button>
                    )}
                    {remoteApplicationUrl && (
                      <a href={remoteApplicationUrl} target="_blank" rel="noopener noreferrer" className="rounded bg-purple-700 px-4 py-2 text-xs font-medium text-white hover:bg-purple-600">
                        Open Deployed Application
                      </a>
                    )}
                    {canRequestManagerApproval && (
                      <button onClick={onRequestReleaseApproval} disabled={deployingProd} className="rounded bg-sky-700 px-4 py-2 text-xs font-semibold text-white hover:bg-sky-600 disabled:opacity-50">
                        {deployingProd ? 'Sending request…' : 'Request manager approval'}
                      </button>
                    )}
                    {releaseApproved && (
                      <button onClick={onInitiateProduction} disabled={deployingProd} className="rounded bg-violet-700 px-4 py-2 text-xs font-semibold text-white hover:bg-violet-600 disabled:opacity-50">
                        {deployingProd ? 'Starting production…' : 'Initiate production'}
                      </button>
                    )}
                  </div>

                  {stagingIsActive && (
                    <StagingProgress status={latestStagingDeployment?.status ?? 'RUNNING'} phase={selected.status === 'staging_cancel_requested' ? 'Stopping the active staging operation…' : stagingPhase} logs={(latestStagingDeployment?.details as { logs?: Array<{ time?: string; message?: string }> } | null)?.logs ?? []} />
                  )}

                  {deployments.length > 0 && (
                    <div className="rounded border border-zinc-800 bg-zinc-900/50 p-4">
                      <div className="mb-3 text-[10px] uppercase tracking-widest text-zinc-500">Deployment History and Worker Logs</div>
                      <div className="space-y-3">
                        {deployments.map(deployment => {
                          const details = (deployment.details ?? {}) as {
                            target?: string; namespace?: string; image?: string; app_name?: string;
                            ingress_hostname?: string; application_port?: number; failure_reason?: string;
                            failure_analysis?: {
                              category?: string; resource?: string | null; likely_cause?: string;
                              recommended_action?: string; proposed_change?: string; missing_module?: string;
                              importer?: string; suggestion_only?: boolean;
                            };
                            logs?: Array<{ time?: string; message?: string }>;
                            smoke?: { status?: string; url?: string | null; message?: string };
                            result?: { rollout?: string; deployment_status?: { ready_replicas?: number; replicas?: number } };
                          }
                          return (
                            <div key={deployment.id} className="rounded border border-zinc-800 p-3 text-xs">
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <span className="font-semibold text-zinc-200">#{deployment.id} · {deployment.status}</span>
                                <span className="text-zinc-500">{deployment.created_at ? new Date(deployment.created_at).toLocaleString() : ''}</span>
                              </div>
                              <div className="mt-2 grid gap-2 sm:grid-cols-2 text-zinc-400">
                                <span>Target: {details.target ?? deployment.deployment_type}</span>
                                <span>Namespace: {details.namespace ?? '—'}</span>
                                <span>Image: {details.image ?? '—'}</span>
                                <span>Deployment / Service: {details.app_name ?? '—'}</span>
                                <span>Application port: {details.application_port ?? '—'}</span>
                                <span>Pod readiness: {details.result?.deployment_status?.ready_replicas ?? 0}/{details.result?.deployment_status?.replicas ?? '—'}</span>
                                <span>Smoke test: {details.smoke?.status ?? 'pending'}</span>
                                <span>URL: {details.smoke?.url ?? 'No public hostname configured'}</span>
                              </div>
                              {details.failure_reason && <p className="mt-2 text-red-400">{details.failure_reason}</p>}
                              {details.failure_analysis && (
                                <section className="mt-3 border-l-2 border-violet-400 bg-violet-50/80 px-3 py-2 text-sm text-slate-800">
                                  <p className="font-semibold text-slate-950">
                                    Deployment diagnosis{details.failure_analysis.resource ? ` · ${details.failure_analysis.resource}` : ''}
                                  </p>
                                  {details.failure_analysis.likely_cause && <p className="mt-1">{details.failure_analysis.likely_cause}</p>}
                                  {details.failure_analysis.missing_module && (
                                    <p className="mt-1 text-slate-700">
                                      Missing module: <code>{details.failure_analysis.missing_module}</code>
                                      {details.failure_analysis.importer ? <> · imported by <code>{details.failure_analysis.importer}</code></> : null}
                                    </p>
                                  )}
                                  {details.failure_analysis.recommended_action && (
                                    <p className="mt-1"><span className="font-medium">Recommended fix:</span> {details.failure_analysis.recommended_action}</p>
                                  )}
                                  {details.failure_analysis.suggestion_only && (
                                    <p className="mt-1 text-slate-600">Review and commit this source change, then stage again. CodeDeck never changes repository source files automatically.</p>
                                  )}
                                </section>
                              )}
                              {deployment.deployment_type === 'remote_staging' && deployment.status === 'SUCCEEDED' && (
                                <button
                                  onClick={async () => {
                                    try {
                                      await cleanupDeployment(selected.id, deployment.id)
                                      await loadProject(selected)
                                    } catch (err) {
                                      setError(err instanceof Error ? err.message : 'Cleanup could not be queued')
                                    }
                                  }}
                                  className="mt-3 rounded border border-red-800/70 px-3 py-1.5 text-[11px] text-red-300 hover:bg-red-950/30"
                                >Queue namespace cleanup</button>
                              )}
                              {details.logs?.length ? (
                                <TerminalBlock text={details.logs.map(line => `${line.time ?? ''} ${line.message ?? ''}`.trim()).join('\n')} maxH="10rem" />
                              ) : null}
                            </div>
                          )
                        })}
                      </div>
                    </div>
                  )}

                  {autoscalingDeploymentId != null && autoscalingStatus && (
                    <section className="rounded border border-zinc-800 bg-zinc-900/50 p-4">
                      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                        <div><div className="text-[10px] uppercase tracking-widest text-zinc-500">Horizontal Pod Autoscaling</div><div className="mt-1 font-mono text-xs text-zinc-300">{autoscalingStatus.namespace}/{autoscalingStatus.deployment_name}</div></div>
                        <span className={`rounded border px-2 py-1 text-[10px] uppercase ${autoscalingStatus.hpa ? 'border-emerald-900 text-emerald-300' : 'border-zinc-700 text-zinc-400'}`}>{autoscalingStatus.hpa ? 'Active' : 'Not configured'}</span>
                      </div>
                      <p className="mb-3 text-[10px] text-zinc-500">HPA adjusts replicas within the configured range and owns the workload replica count while enabled. Removing it restores the saved replica count. CPU and memory targets require Metrics Server and container resource requests.</p>
                      {autoscalingError && <p className="mb-3 rounded border border-red-900/60 p-2 text-xs text-red-300">{autoscalingError}</p>}
                      {autoscalingStatus.monitoring_status !== 'available' && <p className="mb-3 rounded border border-amber-900/60 p-2 text-xs text-amber-300">{autoscalingStatus.message ?? 'Kubernetes monitoring is unavailable; do not treat the last sample as current.'}</p>}
                      {autoscalingStatus.operation && <p className={`mb-3 rounded border p-2 text-xs ${autoscalingStatus.operation.status === 'FAILED' ? 'border-red-900/60 text-red-300' : autoscalingStatus.operation.status === 'QUEUED' || ['RUNNING', 'BUILDING', 'DEPLOYING', 'VERIFYING'].includes(autoscalingStatus.operation.status) ? 'border-sky-900/60 text-sky-300' : 'border-zinc-800 text-zinc-400'}`}>Operation {autoscalingStatus.operation.status}: {autoscalingStatus.operation.message ?? 'No operation detail available.'}</p>}
                      <div className="mb-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                        <label className="text-[10px] text-zinc-500">Minimum replicas<input type="number" min="1" max="8" value={autoscalingConfig.min_replicas} onChange={event => setAutoscalingConfig(config => ({ ...config, min_replicas: Number(event.target.value) }))} className="mt-1 w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200" /></label>
                        <label className="text-[10px] text-zinc-500">Maximum replicas<input type="number" min="1" max="8" value={autoscalingConfig.max_replicas} onChange={event => setAutoscalingConfig(config => ({ ...config, max_replicas: Number(event.target.value) }))} className="mt-1 w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200" /></label>
                        <label className="text-[10px] text-zinc-500">Target CPU utilization (%)<input type="number" min="10" max="95" value={autoscalingConfig.target_cpu_utilization} onChange={event => setAutoscalingConfig(config => ({ ...config, target_cpu_utilization: Number(event.target.value) }))} className="mt-1 w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200" /></label>
                        <label className="text-[10px] text-zinc-500">Target memory utilization (%) · optional<input type="number" min="10" max="95" value={autoscalingConfig.target_memory_utilization ?? ''} onChange={event => setAutoscalingConfig(config => ({ ...config, target_memory_utilization: event.target.value === '' ? null : Number(event.target.value) }))} className="mt-1 w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200" /></label>
                        <label className="text-[10px] text-zinc-500">Scale-up stabilization (seconds)<input type="number" min="0" max="3600" value={autoscalingConfig.behavior.scale_up_stabilization_seconds} onChange={event => setAutoscalingConfig(config => ({ ...config, behavior: { ...config.behavior, scale_up_stabilization_seconds: Number(event.target.value) } }))} className="mt-1 w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200" /></label>
                        <label className="text-[10px] text-zinc-500">Scale-down stabilization (seconds)<input type="number" min="0" max="3600" value={autoscalingConfig.behavior.scale_down_stabilization_seconds} onChange={event => setAutoscalingConfig(config => ({ ...config, behavior: { ...config.behavior, scale_down_stabilization_seconds: Number(event.target.value) } }))} className="mt-1 w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200" /></label>
                      </div>
                      <div className="mb-4 flex flex-wrap gap-2">
                        <button disabled={autoscalingBusy} onClick={async () => {
                          if (!selected || autoscalingDeploymentId == null) return
                          if (autoscalingConfig.min_replicas > autoscalingConfig.max_replicas) { setAutoscalingError('Minimum replicas cannot exceed maximum replicas.'); return }
                          if (!window.confirm('Enable Kubernetes autoscaling for this deployment? Kubernetes will control replica count within your configured range. Metrics Server and CPU resource requests are required; memory scaling also requires memory requests.')) return
                          setAutoscalingBusy(true); setAutoscalingError(null)
                          try {
                            const result = await configureAutoscaling(selected.id, autoscalingDeploymentId, autoscalingConfig)
                            setAutoscalingStatus(await getAutoscaling(selected.id, autoscalingDeploymentId))
                            if (result.status === 'QUEUED') setAutoscalingStatus(previous => previous ? { ...previous, operation: { job_id: result.job_id, status: result.status, message: result.message } } : previous)
                          } catch (err) { setAutoscalingError(err instanceof Error ? err.message : 'Autoscaling configuration failed') }
                          finally { setAutoscalingBusy(false) }
                        }} className="rounded bg-sky-700 px-3 py-2 text-[11px] font-medium text-white hover:bg-sky-600 disabled:opacity-50">{autoscalingBusy ? 'Applying…' : autoscalingStatus.hpa ? 'Update autoscaling' : 'Enable autoscaling'}</button>
                        {autoscalingStatus.hpa && <button disabled={autoscalingBusy} onClick={async () => {
                          if (!selected || autoscalingDeploymentId == null || !window.confirm('Remove the CodeDeck-managed HPA? Kubernetes will stop adjusting replicas and CodeDeck will restore the replica count saved before autoscaling was enabled.')) return
                          setAutoscalingBusy(true); setAutoscalingError(null)
                          try {
                            const result = await disableAutoscaling(selected.id, autoscalingDeploymentId)
                            setAutoscalingStatus(await getAutoscaling(selected.id, autoscalingDeploymentId))
                            if (result.status === 'QUEUED') setAutoscalingStatus(previous => previous ? { ...previous, operation: { job_id: result.job_id, status: result.status, message: result.message } } : previous)
                          } catch (err) { setAutoscalingError(err instanceof Error ? err.message : 'Autoscaling cleanup failed') }
                          finally { setAutoscalingBusy(false) }
                        }} className="rounded border border-red-900 px-3 py-2 text-[11px] text-red-300 hover:bg-red-950/30 disabled:opacity-50">{autoscalingBusy ? 'Working…' : 'Disable autoscaling'}</button>}
                        <span className="self-center text-[9px] text-zinc-600">Last Kubernetes sample: {formatWorkflowTime(autoscalingStatus.sampled_at)}</span>
                      </div>
                      {autoscalingStatus.hpa ? <>
                        <div className="mb-3 grid gap-2 sm:grid-cols-4">
                          <div className="rounded border border-zinc-800 p-2 text-[10px] text-zinc-400">Replicas <strong className="text-zinc-200">{autoscalingStatus.hpa.current_replicas ?? 'Unavailable'}</strong> current · <strong className="text-zinc-200">{autoscalingStatus.hpa.desired_replicas ?? 'Unavailable'}</strong> desired</div>
                          <div className="rounded border border-zinc-800 p-2 text-[10px] text-zinc-400">Ready replicas <strong className="text-zinc-200">{autoscalingStatus.rollout ? `${autoscalingStatus.rollout.ready_replicas}/${autoscalingStatus.rollout.desired_replicas}` : 'Unavailable'}</strong></div>
                          <div className="rounded border border-zinc-800 p-2 text-[10px] text-zinc-400">Range <strong className="text-zinc-200">{autoscalingStatus.hpa.min_replicas}–{autoscalingStatus.hpa.max_replicas}</strong></div>
                          {(['cpu', 'memory'] as const).map(resource => {
                            const current = autoscalingStatus.hpa?.current_metrics?.find(metric => metric.name === resource)?.average_utilization
                            const target = autoscalingStatus.hpa?.targets?.find(metric => metric.name === resource)?.average_utilization
                            return <div key={resource} className="rounded border border-zinc-800 p-2 text-[10px] text-zinc-400">{resource.toUpperCase()} utilization <strong className="text-zinc-200">{current == null ? 'Unavailable' : `${current}%`}</strong> / target {target == null ? '—' : `${target}%`}</div>
                          })}
                        </div>
                        <div className="mb-4 text-[10px] text-zinc-500">Autoscaler state: {autoscalingStatus.hpa.conditions?.filter(condition => condition.status === 'False').map(condition => `${condition.type}: ${condition.message ?? condition.reason ?? 'not ready'}`).join(' · ') || 'Active; no unhealthy HPA conditions reported.'}</div>
                      </> : <div className="mb-4 rounded border border-zinc-800 p-3 text-[10px] text-zinc-500">{autoscalingStatus.metrics.status === 'unavailable' ? autoscalingStatus.metrics.message : 'No CodeDeck autoscaler is attached to this deployment.'}</div>}
                      {autoscalingStatus.hpa && autoscalingStatus.deployment_name.endsWith('-staging') && <details className="mb-4 rounded border border-zinc-800 px-3 py-2 text-[10px] text-zinc-400"><summary className="cursor-pointer text-zinc-300">Controlled staging demonstration</summary><ol className="mt-2 list-decimal space-y-1 pl-4"><li>Record the actual current and desired replica counts above.</li><li>Send a short, rate-limited load only to a test CPU-intensive route on this isolated staging deployment.</li><li>Watch actual CPU utilization against the configured target; HPA reconciliation is not immediate.</li><li>When sustained utilization crosses the target, observe Kubernetes increase desired replicas.</li><li>Watch current and ready replicas until the additional pods become ready.</li><li>Stop the load and observe the actual replica samples through the configured scale-down stabilization window.</li><li>Use a non-production endpoint only. CodeDeck does not generate traffic automatically.</li></ol><p className="mt-2 text-zinc-600">A bounded example and prerequisites are in docs/kubernetes-autoscaling.md.</p></details>}
                      {autoscalingStatus.events.length > 0 && <div><div className="mb-2 text-[10px] uppercase tracking-widest text-zinc-500">Replica history · observed Kubernetes samples</div><div className="flex h-24 items-end gap-2 overflow-x-auto rounded border border-zinc-800 px-3 pt-2">{autoscalingStatus.events.map(event => {
                        const max = Math.max(1, ...autoscalingStatus.events.map(sample => sample.current_replicas ?? 0), ...autoscalingStatus.events.map(sample => sample.desired_replicas ?? 0))
                        return <div key={event.id} title={`${formatWorkflowTime(event.occurred_at)} · current ${event.current_replicas ?? 'unavailable'}, desired ${event.desired_replicas ?? 'unavailable'}`} className="flex h-full min-w-8 flex-col items-center justify-end gap-1"><div className="w-5 rounded-t bg-sky-500/70" style={{ height: event.desired_replicas == null && event.current_replicas == null ? '0%' : `${Math.max(8, ((event.desired_replicas ?? event.current_replicas ?? 0) / max) * 75)}%` }} /><span className="pb-1 text-[8px] text-zinc-600">{event.current_replicas ?? '—'}</span></div>
                      })}</div><div className="mt-1 flex justify-between text-[9px] text-zinc-600"><span>{formatWorkflowTime(autoscalingStatus.events[0].occurred_at)}</span><span>{formatWorkflowTime(autoscalingStatus.events[autoscalingStatus.events.length - 1].occurred_at)}</span></div></div>}
                    </section>
                  )}

                  {/* Smoke result. A repository's own routes are unknown, so
                      only the persisted EC2 ingress URL is shown. */}
                  {smokeResult && (
                    <div className={`rounded border p-4 text-xs ${
                      smokeResult.status === 'passed'
                        ? 'border-emerald-700/30 bg-emerald-950/20'
                        : 'border-red-700/30 bg-red-950/20'
                    }`}>
                      <div className="text-[10px] uppercase tracking-widest text-zinc-500 mb-2">Smoke Test</div>
                      <div className={`font-bold flex items-center gap-1.5 ${smokeResult.status === 'passed' ? 'text-emerald-400' : 'text-red-400'}`}>
                        <span>{smokeResult.status === 'passed' ? 'PASSED' : 'FAILED'}</span>
                        <span className="font-normal text-zinc-500">·</span>
                        <span className="font-normal text-zinc-400">{String(smokeResult.message ?? '')}</span>
                      </div>
                      {remoteApplicationUrl && <div className="mt-3"><a href={remoteApplicationUrl} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1.5 rounded bg-emerald-600/20 px-3 py-1.5 text-xs text-emerald-300 hover:bg-emerald-600/30 border border-emerald-500/30 font-medium transition-colors">Open deployed application <span className="text-[10px] opacity-70">↗</span></a></div>}
                    </div>
                  )}

                  {/* Deployment history */}
                  {deployments.length > 0 && (
                    <>
                      <div className="text-[10px] uppercase tracking-widest text-zinc-600 mt-2">Deployment History</div>
                      <div className="space-y-1.5">
                        {deployments.map(d => (
                          <div key={d.id} className="flex items-center gap-3 rounded border border-zinc-800 px-3 py-2 text-xs">
                            <span className="text-zinc-300 capitalize">{d.environment}</span>
                            <span className="text-zinc-500">{d.deployment_type.replaceAll('_', ' ')}</span>
                            <span className="text-zinc-400 capitalize">{d.environment}</span>
                            <span className={`ml-auto font-semibold ${
                              ['healthy', 'succeeded', 'SUCCEEDED'].includes(d.status) ? 'text-emerald-400' :
                              ['failed', 'FAILED'].includes(d.status) ? 'text-red-400' : 'text-zinc-400'
                            }`}>{d.status}</span>
                            <span className="text-zinc-600">{new Date(d.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</span>
                          </div>
                        ))}
                      </div>
                    </>
                  )}

                  {/* Failure analysis */}
                  {failureAnalysis && (
                    <div className="rounded border border-orange-700/30 bg-orange-950/20 p-4 text-xs">
                      <div className="text-[10px] uppercase tracking-widest text-orange-900 mb-2">Failure explanation · {String(failureAnalysis.source ?? 'worker output')}</div>
                      {failureAnalysis.repository_status === 'incompatible_or_faulty' && (
                        <div className="mb-2 rounded border border-red-700/40 bg-red-950/30 px-2 py-1 text-[10px] font-semibold uppercase tracking-wide text-red-300">
                          Repository incompatible or incomplete
                        </div>
                      )}
                      <FormattedText text={String(failureAnalysis.likely_cause ?? 'No analysis')} />
                      {Boolean(failureAnalysis.recommended_action || failureAnalysis.suggested_fix) && (
                        <p className="mt-2 text-zinc-800">Recommended action{failureAnalysis.suggestion_only ? ' · AI suggestion' : ''}: {String(failureAnalysis.recommended_action ?? failureAnalysis.suggested_fix)}</p>
                      )}
                      {Boolean(failureAnalysis.details || failureAnalysis.evidence) && (
                        <details className="mt-3 rounded border border-zinc-800 bg-zinc-950/70 p-2">
                          <summary className="cursor-pointer text-zinc-800">Show original worker evidence</summary>
                          <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words font-mono text-[10px] leading-relaxed text-zinc-800">{String(failureAnalysis.evidence ?? failureAnalysis.details)}</pre>
                        </details>
                      )}
                    </div>
                  )}
                </>
              )}
            </div>
          )}

          {/* ── LOGS ── */}
          {page === 'logs' && (
            <div className="space-y-4 max-w-4xl">
              <SectionTitle>Activity Logs</SectionTitle>
              <div className="flex justify-between items-center">
                <div className="text-xs text-zinc-500">{logs.length} entries</div>
                <button onClick={() => setLogs([])} className="text-xs text-zinc-600 hover:text-zinc-400">Clear</button>
              </div>
              <div className="overflow-y-auto rounded border border-zinc-800 bg-zinc-950" style={{ maxHeight: 'calc(100vh - 14rem)' }}>
                {logs.length === 0 ? (
                  <div className="p-6 text-center text-xs text-zinc-700">No log entries yet. Run analysis or deployment.</div>
                ) : (
                  <div className="divide-y divide-zinc-900">
                    {logs.map((entry, i) => (
                      <div key={i} className="flex gap-3 px-4 py-2 text-xs hover:bg-zinc-900/40">
                        <span className="shrink-0 text-zinc-700 tabular-nums">{entry.ts}</span>
                        <span className={`shrink-0 w-20 font-semibold ${
                          entry.tag === 'Analysis' ? 'text-sky-400' :
                          entry.tag === 'Q&A' ? 'text-purple-400' :
                          entry.tag === 'Testing' ? 'text-yellow-400' :
                          entry.tag.startsWith('Docker') ? 'text-orange-400' :
                          'text-zinc-400'
                        }`}>[{entry.tag}]</span>
                        <span className={entry.text.startsWith('ERROR') ? 'text-red-300' : 'text-zinc-300'}>{entry.text}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}

        </main>
      </div>
      {showDeleteProject && selected && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4" onMouseDown={event => { if (event.target === event.currentTarget && !deletingProject) setShowDeleteProject(false) }}>
          <section role="dialog" aria-modal="true" aria-labelledby="delete-project-title" className="w-full max-w-md rounded-xl border border-zinc-700 bg-zinc-900 p-5 shadow-2xl">
            <h2 id="delete-project-title" className="text-base font-semibold text-zinc-100">Delete {selected.repository_name}?</h2>
            <p className="mt-2 text-sm leading-6 text-zinc-400">This permanently removes the project and its analysis, generated files, pipeline steps, and deployment history. First clear its workspace and undeploy resources. Approval audit history is retained and may block deletion.</p>
            {projectDeleteResult && <p role={projectDeleteSucceeded ? 'status' : 'alert'} className={`mt-3 rounded border px-3 py-2 text-xs ${projectDeleteSucceeded ? 'border-emerald-800 bg-emerald-950/30 text-emerald-300' : 'border-red-900/60 bg-red-950/30 text-red-300'}`}>{projectDeleteResult}</p>}
            <div className="mt-5 flex justify-end gap-2">
              <button disabled={deletingProject} onClick={() => { if (projectDeleteSucceeded) { setSelected(null); setAnalysis(null); setFiles([]); setDeployments([]) } setShowDeleteProject(false) }} className="rounded border border-zinc-700 px-3 py-2 text-xs font-medium text-zinc-300 hover:bg-zinc-800 disabled:opacity-50">{projectDeleteSucceeded ? 'Done' : 'No, cancel'}</button>
              {!projectDeleteSucceeded && <button disabled={deletingProject} onClick={() => void onConfirmDeleteProject()} className="rounded bg-red-700 px-3 py-2 text-xs font-semibold text-white hover:bg-red-600 disabled:opacity-50">{deletingProject ? 'Deleting…' : 'Yes, delete project'}</button>}
            </div>
          </section>
        </div>
      )}
    </div>
  )
}
