import { useMemo, useState } from 'react'

type GraphNode = { id: string; label: string; kind: string; file_path: string | null; file_count: number; source_paths: string[] }
type GraphEdge = { source: string; target: string; kind: string; evidence_count: number }
type Graph = { status: string; file_count: number; truncated: boolean; nodes: GraphNode[]; edges: GraphEdge[] }

export default function ArchitectureGraph({ graph, repositoryUrl, commitId }: { graph?: Graph; repositoryUrl: string; commitId?: string | null }) {
  const [filter, setFilter] = useState('')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const nodes = useMemo(() => graph?.nodes ?? [], [graph?.nodes])
  const visible = useMemo(() => nodes.filter(node => node.label.toLowerCase().includes(filter.toLowerCase()) || (node.file_path ?? '').toLowerCase().includes(filter.toLowerCase())).slice(0, 32), [nodes, filter])
  const positions = useMemo(() => new Map(visible.map((node, index) => [node.id, { x: 20 + (index % 4) * 180, y: 22 + Math.floor(index / 4) * 92 }] as const)), [visible])
  const visibleEdges = (graph?.edges ?? []).filter(edge => positions.has(edge.source) && positions.has(edge.target)).slice(0, 80)
  const height = Math.max(116, Math.ceil(visible.length / 4) * 92 + 20)
  const selected = visible.find(node => node.id === selectedId) ?? null
  const fileUrl = (path: string) => `${repositoryUrl.replace(/\.git$/, '').replace(/\/$/, '')}/blob/${commitId || 'HEAD'}/${path.split('/').map(encodeURIComponent).join('/')}`
  if (!graph || graph.status === 'empty') return <p className="text-xs text-zinc-600">No source modules were available to map.</p>
  return <div className="space-y-3">
    <div className="flex flex-wrap items-center justify-between gap-2"><p className="text-xs text-zinc-600">{graph.file_count} source files analyzed. Connections represent source import statements.</p><input aria-label="Filter architecture modules" value={filter} onChange={event => setFilter(event.target.value)} placeholder="Filter modules or paths" className="w-full max-w-56 rounded border border-zinc-300 bg-white px-2 py-1.5 text-xs" /></div>
    <div className="overflow-x-auto rounded-lg border border-zinc-800 bg-[#0e172b]"><svg role="img" aria-label="Repository module dependency graph" viewBox={`0 0 740 ${height}`} className="min-w-[740px] w-full">
      <defs>
        <pattern id="architecture-grid" width="18" height="18" patternUnits="userSpaceOnUse"><path d="M 18 0 L 0 0 0 18" fill="none" stroke="#1b2941" strokeWidth=".6" /></pattern>
        <marker id="arrow" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path d="M0 0 L7 3.5 L0 7 Z" fill="#8292b0" /></marker>
      </defs>
      <rect width="100%" height="100%" fill="url(#architecture-grid)" />
      {visibleEdges.map((edge, index) => { const a = positions.get(edge.source)!; const b = positions.get(edge.target)!; const isRelated = selectedId === edge.source || selectedId === edge.target; return <g key={`${edge.source}-${edge.target}-${index}`}><path d={`M ${a.x + 150} ${a.y + 27} C ${a.x + 175} ${a.y + 27}, ${b.x - 22} ${b.y + 27}, ${b.x} ${b.y + 27}`} fill="none" stroke={isRelated ? '#818cf8' : '#465775'} strokeWidth={isRelated ? '2' : '1.2'} markerEnd="url(#arrow)" /><title>{edge.evidence_count} observed import(s)</title></g> })}
      {visible.map(node => { const p = positions.get(node.id)!; const isSelected = selectedId === node.id; return <g key={node.id} role="button" tabIndex={0} aria-label={`Select ${node.label}`} onClick={() => setSelectedId(isSelected ? null : node.id)} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); setSelectedId(isSelected ? null : node.id) } }} style={{ cursor: 'pointer', outline: 'none' }}>
        <rect x={p.x} y={p.y} width="150" height="56" rx="7" fill={isSelected ? '#202c4b' : node.kind === 'external_dependency' ? '#17243a' : '#141d32'} stroke={isSelected ? '#818cf8' : '#34425d'} strokeWidth={isSelected ? '2' : '1'} />
        <text x={p.x + 10} y={p.y + 21} fill="#e2e8f0" fontSize="12" fontWeight="600">{node.label.slice(0, 21)}</text>
        <text x={p.x + 10} y={p.y + 40} fill="#94a3b8" fontSize="10">{node.kind === 'internal_module' ? `${node.file_count} file(s)` : 'External dependency'}</text>
      </g> })}
    </svg></div>
    {visible.length === 0 ? <p className="text-xs text-zinc-600">No modules match that filter.</p> : <div className="flex flex-wrap gap-2">{visible.filter(node => node.kind === 'internal_module' && node.file_path).map(node => <a key={node.id} href={fileUrl(node.file_path!)} target="_blank" rel="noreferrer" className="rounded border border-zinc-200 bg-white px-2 py-1 text-[10px] font-medium text-zinc-800 hover:bg-violet-50">Open {node.file_path}</a>)}</div>}
    {selected && <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-3">
      <div className="text-sm font-semibold text-zinc-100">{selected.label}</div>
      <div className="mt-1 text-[11px] text-zinc-400">{selected.kind === 'internal_module' ? `${selected.file_count} source file(s) in this module` : 'Observed external import dependency'}</div>
      <div className="mt-3 flex flex-wrap gap-2">{selected.source_paths.map(path => <a key={path} href={fileUrl(path)} target="_blank" rel="noreferrer" className="rounded border border-zinc-700 bg-zinc-800 px-2 py-1 font-mono text-[10px] text-zinc-200 hover:border-indigo-400">{path}</a>)}</div>
      {visibleEdges.some(edge => edge.source === selected.id || edge.target === selected.id) && <p className="mt-3 text-[10px] text-zinc-500">Connected modules: {visibleEdges.filter(edge => edge.source === selected.id || edge.target === selected.id).map(edge => positions.get(edge.source === selected.id ? edge.target : edge.source) && visible.find(node => node.id === (edge.source === selected.id ? edge.target : edge.source))?.label).filter(Boolean).join(', ')}</p>}
    </section>}
    {graph.truncated && <p className="text-[10px] text-zinc-500">The graph is capped at 4,000 source files and 80 visible modules for performance. Filter to explore a subset.</p>}
  </div>
}
