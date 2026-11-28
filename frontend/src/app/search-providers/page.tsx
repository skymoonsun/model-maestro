'use client';

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowDown, ArrowUp, Pencil, Plus, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import { apiErrorMessage, searchProvidersApi, type SearchProvider, type SearchProviderInput } from '@/lib/api';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Switch } from '@/components/ui/switch';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';

const cap = (text: string) => (text.trim() === '' ? null : Math.max(1, Number(text) || 1));

function ProviderDialog({ provider, kinds, onClose }: { provider: SearchProvider | null; kinds: string[]; onClose: () => void }) {
    const queryClient = useQueryClient();
    const [name, setName] = useState(provider?.name || '');
    const [kind, setKind] = useState(provider?.kind || kinds[0] || 'ollama');
    const [baseUrl, setBaseUrl] = useState(provider?.base_url || '');
    const [apiKey, setApiKey] = useState('');
    const [dailyCap, setDailyCap] = useState(provider?.daily_cap?.toString() || '');
    const [monthlyCap, setMonthlyCap] = useState(provider?.monthly_cap?.toString() || '');

    const save = useMutation({
        mutationFn: () => {
            const data: SearchProviderInput = {
                name, base_url: baseUrl.trim() || null, daily_cap: cap(dailyCap), monthly_cap: cap(monthlyCap),
                ...(apiKey ? { api_key: apiKey } : {}),
            };
            return provider ? searchProvidersApi.update(provider.id, data) : searchProvidersApi.create({ ...data, kind });
        },
        onSuccess: () => { queryClient.invalidateQueries({ queryKey: ['search-providers'] }); toast.success('Provider saved'); onClose(); },
        onError: (error) => toast.error(apiErrorMessage(error)),
    });

    return (
        <DialogContent>
            <DialogHeader><DialogTitle>{provider ? `Edit ${provider.name}` : 'New search provider'}</DialogTitle></DialogHeader>
            <div className="space-y-3 py-2">
                <div><label className="text-sm text-muted-foreground">Name</label>
                    <Input value={name} onChange={(e) => setName(e.target.value)} /></div>
                <div><label className="text-sm text-muted-foreground">Kind</label>
                    <select className="w-full h-9 rounded-md border border-input bg-background px-3 text-sm"
                        value={kind} disabled={!!provider} onChange={(e) => setKind(e.target.value)}>
                        {kinds.map((entry) => <option key={entry} value={entry}>{entry}</option>)}
                    </select></div>
                <div><label className="text-sm text-muted-foreground">Address {kind === 'searxng' ? '(your instance, required)' : '(optional)'}</label>
                    <Input value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)}
                        placeholder={provider?.default_base_url || (kind === 'searxng' ? 'https://searx.example.org' : 'default')} /></div>
                <div><label className="text-sm text-muted-foreground">API key {provider?.has_key && '(stored — leave empty to keep)'}</label>
                    <Input type="password" autoComplete="off" value={apiKey} onChange={(e) => setApiKey(e.target.value)} /></div>
                <div className="grid grid-cols-2 gap-3">
                    <div><label className="text-sm text-muted-foreground">Daily cap</label>
                        <Input type="number" min={1} value={dailyCap} onChange={(e) => setDailyCap(e.target.value)} placeholder="none" /></div>
                    <div><label className="text-sm text-muted-foreground">Monthly cap</label>
                        <Input type="number" min={1} value={monthlyCap} onChange={(e) => setMonthlyCap(e.target.value)} placeholder="none" /></div>
                </div>
            </div>
            <DialogFooter>
                <Button variant="outline" onClick={onClose}>Cancel</Button>
                <Button onClick={() => save.mutate()} disabled={save.isPending || !name.trim()}>Save</Button>
            </DialogFooter>
        </DialogContent>
    );
}

export default function SearchProvidersPage() {
    const queryClient = useQueryClient();
    const [editing, setEditing] = useState<SearchProvider | null | undefined>(undefined);
    const [query, setQuery] = useState('');
    const pool = useQuery({ queryKey: ['search-providers'], queryFn: searchProvidersApi.list });
    const providers = pool.data?.providers || [];
    const refresh = () => queryClient.invalidateQueries({ queryKey: ['search-providers'] });
    const onError = (error: unknown) => toast.error(apiErrorMessage(error));

    const toggle = useMutation({
        mutationFn: (p: SearchProvider) => searchProvidersApi.update(p.id, { is_active: !p.is_active }), onSuccess: refresh, onError });
    const remove = useMutation({ mutationFn: (p: SearchProvider) => searchProvidersApi.delete(p.id), onSuccess: refresh, onError });
    const reorder = useMutation({ mutationFn: (ids: number[]) => searchProvidersApi.reorder(ids), onSuccess: refresh, onError });
    const test = useMutation({ mutationFn: () => searchProvidersApi.test(query), onSuccess: refresh, onError });

    const move = (index: number, by: number) => {
        const ids = providers.map((p) => p.id);
        const target = index + by;
        if (target < 0 || target >= ids.length) return;
        [ids[index], ids[target]] = [ids[target], ids[index]];
        reorder.mutate(ids);
    };

    return (
        <div className="space-y-6">
            <Card>
                <CardHeader>
                    <CardTitle className="flex items-center justify-between">
                        Web search providers
                        <Button size="sm" onClick={() => setEditing(null)}><Plus className="h-4 w-4 mr-2" /> Add provider</Button>
                    </CardTitle>
                    <CardDescription>
                        A search goes to the first usable provider, top to bottom. One over its quota or cooling down after a
                        failure is skipped. With no provider here, the single address in Settings is used.
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    {pool.isLoading ? <Skeleton className="h-32 w-full" /> : (
                        <Table>
                            <TableHeader>
                                <TableRow>
                                    <TableHead>Order</TableHead><TableHead>Name</TableHead><TableHead>Kind</TableHead>
                                    <TableHead>Today</TableHead><TableHead>This month</TableHead><TableHead>Health</TableHead>
                                    <TableHead>Active</TableHead><TableHead />
                                </TableRow>
                            </TableHeader>
                            <TableBody>
                                {providers.map((provider, index) => (
                                    <TableRow key={provider.id}>
                                        <TableCell className="whitespace-nowrap">
                                            <Button variant="ghost" size="icon" disabled={index === 0} onClick={() => move(index, -1)} aria-label="Up"><ArrowUp className="h-4 w-4" /></Button>
                                            <Button variant="ghost" size="icon" disabled={index === providers.length - 1} onClick={() => move(index, 1)} aria-label="Down"><ArrowDown className="h-4 w-4" /></Button>
                                        </TableCell>
                                        <TableCell className="font-medium">{provider.name}{!provider.has_key && provider.kind !== 'searxng' && <Badge variant="destructive" className="ml-2">no key</Badge>}</TableCell>
                                        <TableCell>{provider.kind}</TableCell>
                                        <TableCell>{provider.usage_day_count}{provider.daily_cap ? ` / ${provider.daily_cap}` : ''}</TableCell>
                                        <TableCell>{provider.usage_month_count}{provider.monthly_cap ? ` / ${provider.monthly_cap}` : ''}</TableCell>
                                        <TableCell title={provider.last_error || ''}>
                                            <Badge variant={provider.health_status === 'unhealthy' ? 'destructive' : 'outline'}>{provider.health_status}</Badge>
                                        </TableCell>
                                        <TableCell><Switch checked={provider.is_active} onCheckedChange={() => toggle.mutate(provider)} /></TableCell>
                                        <TableCell className="text-right whitespace-nowrap">
                                            <Button variant="ghost" size="icon" onClick={() => setEditing(provider)} aria-label="Edit"><Pencil className="h-4 w-4" /></Button>
                                            <Button variant="ghost" size="icon" aria-label="Delete"
                                                onClick={() => { if (window.confirm(`Remove "${provider.name}"?`)) remove.mutate(provider); }}>
                                                <Trash2 className="h-4 w-4" />
                                            </Button>
                                        </TableCell>
                                    </TableRow>
                                ))}
                                {!providers.length && (
                                    <TableRow><TableCell colSpan={8} className="text-center text-muted-foreground">No providers yet</TableCell></TableRow>
                                )}
                            </TableBody>
                        </Table>
                    )}
                </CardContent>
            </Card>

            <Card>
                <CardHeader>
                    <CardTitle>Try a search</CardTitle>
                    <CardDescription>A real search through the pool; it counts against the answering provider&apos;s quota.</CardDescription>
                </CardHeader>
                <CardContent className="space-y-3">
                    <form className="flex gap-2" onSubmit={(event) => { event.preventDefault(); if (query.trim()) test.mutate(); }}>
                        <Input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="latest python release" />
                        <Button type="submit" disabled={test.isPending || !query.trim()}>Search</Button>
                    </form>
                    {test.data && (
                        <div className="space-y-2 text-sm">
                            <div>
                                {test.data.provider ? <>Answered by <Badge>{test.data.provider}</Badge></> : <span className="text-destructive">{test.data.error}</span>}
                                {test.data.tried.map((attempt) => (
                                    <span key={attempt.provider} className="ml-2 text-muted-foreground">{attempt.provider} failed: {attempt.error}</span>
                                ))}
                            </div>
                            {test.data.results.map((result) => (
                                <div key={result.url}>
                                    <a className="font-medium underline" href={result.url} target="_blank" rel="noreferrer noopener">{result.title || result.url}</a>
                                    <div className="text-muted-foreground">{result.snippet}</div>
                                </div>
                            ))}
                        </div>
                    )}
                </CardContent>
            </Card>

            <Dialog open={editing !== undefined} onOpenChange={(open) => { if (!open) setEditing(undefined); }}>
                {editing !== undefined && (
                    <ProviderDialog provider={editing} kinds={pool.data?.kinds || ['ollama']} onClose={() => setEditing(undefined)} />
                )}
            </Dialog>
        </div>
    );
}
