'use client';

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { apiErrorMessage, groupRoutingApi, modelGroupsApi, type GroupRoutingSettings } from '@/lib/api';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Switch } from '@/components/ui/switch';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { Textarea } from '@/components/ui/textarea';

const STRATEGIES = ['round_robin', 'weighted', 'priority', 'auto', 'flow'];
const pretty = (value: unknown) => (value === null || value === undefined ? '' : JSON.stringify(value, null, 2));

/** JSON text -> value; '' -> null; throws with a readable message when it is not JSON. */
function parse(name: string, text: string): unknown {
    if (!text.trim()) return null;
    try {
        return JSON.parse(text);
    } catch (error) {
        throw new Error(`${name} is not valid JSON: ${(error as Error).message}`);
    }
}

type LoadedGroup = GroupRoutingSettings & { members: { id: number; model_display_name: string }[] };

function GroupRouting({ name }: { name: string }) {
    const group = useQuery({ queryKey: ['group-routing', name], queryFn: () => groupRoutingApi.get(name) });
    if (group.isLoading) return <Skeleton className="h-64 w-full" />;
    if (!group.data) return <p className="text-sm text-destructive">{apiErrorMessage(group.error)}</p>;
    // The form starts from what is stored and is the admin's draft from then on.
    return <RoutingForm name={name} stored={group.data} />;
}

function RoutingForm({ name, stored }: { name: string; stored: LoadedGroup }) {
    const queryClient = useQueryClient();
    const group = { data: stored };
    const traces = useQuery({ queryKey: ['group-routing', name, 'traces'], queryFn: () => groupRoutingApi.traces(name, 30) });
    const [strategy, setStrategy] = useState(stored.strategy);
    const [flow, setFlow] = useState(pretty(stored.flow_config));
    const [rules, setRules] = useState(pretty(stored.auto_rules));
    const [categories, setCategories] = useState(pretty(stored.content_categories));
    const [routerModel, setRouterModel] = useState(stored.router_model || '');
    const [cacheEnabled, setCacheEnabled] = useState(stored.cache_enabled);
    const [cacheGlobal, setCacheGlobal] = useState(stored.cache_scope === 'global');
    const [prompt, setPrompt] = useState('');

    const save = useMutation({
        mutationFn: async () => {
            const data: Partial<GroupRoutingSettings> = {
                strategy,
                flow_config: parse('The flow', flow) as GroupRoutingSettings['flow_config'],
                auto_rules: parse('The rules', rules) as GroupRoutingSettings['auto_rules'],
                content_categories: parse('The categories', categories) as GroupRoutingSettings['content_categories'],
                router_model: routerModel.trim() || null,
                cache_enabled: cacheEnabled,
                cache_scope: cacheGlobal ? 'global' : 'isolated',
            };
            return groupRoutingApi.update(name, data);
        },
        onSuccess: () => { queryClient.invalidateQueries({ queryKey: ['group-routing', name] }); toast.success('Routing saved'); },
        onError: (error) => toast.error(apiErrorMessage(error), { duration: 12000 }),
    });
    const simulate = useMutation({
        mutationFn: () => groupRoutingApi.simulate(name, prompt),
        onError: (error) => toast.error(apiErrorMessage(error)),
    });

    return (
        <div className="space-y-6">
            <Card>
                <CardHeader>
                    <CardTitle>How “{name}” picks a member</CardTitle>
                    <CardDescription>
                        Members: {group.data.members.map((member) => (
                            <Badge key={member.id} variant="secondary" className="mr-1 font-mono">{member.model_display_name} #{member.id}</Badge>
                        ))}
                    </CardDescription>
                </CardHeader>
                <CardContent className="space-y-4">
                    <div className="flex flex-wrap items-center gap-4">
                        <label className="text-sm">Strategy
                            <select className="ml-2 h-9 rounded-md border border-input bg-background px-3 text-sm"
                                value={strategy} onChange={(e) => setStrategy(e.target.value)}>
                                {STRATEGIES.map((value) => <option key={value} value={value}>{value}</option>)}
                            </select>
                        </label>
                        <label className="flex items-center gap-2 text-sm">
                            <Switch checked={cacheEnabled} onCheckedChange={setCacheEnabled} /> Response cache
                        </label>
                        <label className="flex items-center gap-2 text-sm" title="Users share cached answers instead of each having their own">
                            <Switch checked={cacheGlobal} onCheckedChange={setCacheGlobal} disabled={!cacheEnabled} /> Shared between users
                        </label>
                    </div>

                    {strategy === 'auto' && (
                        <div>
                            <label className="text-sm text-muted-foreground">
                                Rules, in order — e.g. <code>{'[{"condition":"is_vision","target_model":"…"},{"condition":"input_tokens_gte","value":8000,"target_model":"…"}]'}</code>
                            </label>
                            <Textarea rows={6} className="font-mono text-xs" value={rules} onChange={(e) => setRules(e.target.value)} />
                        </div>
                    )}

                    {strategy === 'flow' && (
                        <>
                            <div>
                                <label className="text-sm text-muted-foreground">
                                    Flow — <code>{'{"nodes":[…],"edges":[…],"default_target":null}'}</code>. Member nodes name a member by its <code>member_id</code> (the # above).
                                </label>
                                <Textarea rows={16} className="font-mono text-xs" value={flow} onChange={(e) => setFlow(e.target.value)} />
                            </div>
                            <div className="grid gap-4 md:grid-cols-2">
                                <div>
                                    <label className="text-sm text-muted-foreground">Categories for content / semantic routers</label>
                                    <Textarea rows={5} className="font-mono text-xs" value={categories} onChange={(e) => setCategories(e.target.value)}
                                        placeholder={'[{"name":"code","description":"Programming questions"}]'} />
                                </div>
                                <div>
                                    <label className="text-sm text-muted-foreground">Classifier model (content routers)</label>
                                    <Input value={routerModel} onChange={(e) => setRouterModel(e.target.value)} placeholder="a small, fast model" />
                                </div>
                            </div>
                        </>
                    )}

                    <Button onClick={() => save.mutate()} disabled={save.isPending}>Save routing</Button>
                    <p className="text-xs text-muted-foreground">
                        A flow or rule set that does not hold together is refused with every reason. A graphical flow editor is not part of this panel yet.
                    </p>
                </CardContent>
            </Card>

            <Card>
                <CardHeader>
                    <CardTitle>Where would a request go?</CardTitle>
                    <CardDescription>Nothing is sent to the chosen model. A content or semantic router does ask its classifier.</CardDescription>
                </CardHeader>
                <CardContent className="space-y-3">
                    <form className="flex gap-2" onSubmit={(event) => { event.preventDefault(); if (prompt.trim()) simulate.mutate(); }}>
                        <Input value={prompt} onChange={(e) => setPrompt(e.target.value)} placeholder="A prompt to route…" />
                        <Button type="submit" disabled={simulate.isPending || !prompt.trim()}>Simulate</Button>
                    </form>
                    {simulate.data && (
                        <div className="text-sm space-y-2">
                            <div>Goes to <Badge className="font-mono">{simulate.data.resolved_model || 'nobody'}</Badge></div>
                            <pre className="rounded-md bg-muted p-3 text-xs overflow-auto">{pretty(simulate.data.steps)}</pre>
                        </div>
                    )}
                </CardContent>
            </Card>

            <Card>
                <CardHeader>
                    <CardTitle>Recent routing decisions</CardTitle>
                    <CardDescription>Kept for flow and auto groups: the first pick, and every retry or hand-over on the way.</CardDescription>
                </CardHeader>
                <CardContent>
                    <Table>
                        <TableHeader>
                            <TableRow>
                                <TableHead>When</TableHead><TableHead>User</TableHead><TableHead>Ended on</TableHead>
                                <TableHead>Status</TableHead><TableHead>Attempts</TableHead><TableHead>Path</TableHead>
                            </TableRow>
                        </TableHeader>
                        <TableBody>
                            {(traces.data || []).map((trace) => (
                                <TableRow key={trace.id}>
                                    <TableCell className="whitespace-nowrap text-xs">{trace.created_at ? new Date(trace.created_at).toLocaleString() : '—'}</TableCell>
                                    <TableCell>{trace.username || '—'}</TableCell>
                                    <TableCell className="font-mono text-xs">{trace.selected_model || '—'}</TableCell>
                                    <TableCell><Badge variant={trace.outcome === 'ok' ? 'outline' : 'destructive'}>{trace.status_code ?? '—'}</Badge></TableCell>
                                    <TableCell>{trace.attempts}</TableCell>
                                    <TableCell className="font-mono text-xs">
                                        {trace.path.map((step) => String(step.type) + (step.model ? `→${step.model}` : step.label !== undefined ? `=${step.label ?? 'none'}` : '')).join('  ·  ')}
                                    </TableCell>
                                </TableRow>
                            ))}
                            {!traces.data?.length && <TableRow><TableCell colSpan={6} className="text-center text-muted-foreground">No decisions recorded</TableCell></TableRow>}
                        </TableBody>
                    </Table>
                </CardContent>
            </Card>
        </div>
    );
}

export default function GroupRoutingPage() {
    const groups = useQuery({ queryKey: ['model-groups'], queryFn: modelGroupsApi.list });
    const [selected, setSelected] = useState('');
    const names: string[] = ((groups.data as unknown as { groups?: { name: string }[] })?.groups || []).map((group) => group.name);
    const current = selected || names[0] || '';

    if (groups.isLoading) return <Skeleton className="h-32 w-full" />;
    if (!names.length) return <p className="text-sm text-muted-foreground">Create a model group first (AI Models → Groups).</p>;

    return (
        <div className="space-y-6">
            <div className="flex flex-wrap gap-1">
                {names.map((name) => (
                    <Button key={name} size="sm" variant={name === current ? 'default' : 'outline'} onClick={() => setSelected(name)}>{name}</Button>
                ))}
            </div>
            <GroupRouting key={current} name={current} />
        </div>
    );
}
