'use client';

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { RefreshCw, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import { apiErrorMessage, costsApi, responseCacheApi, type CostFilters, type CostRow, type PriceInput } from '@/lib/api';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';

const usd = (value: number) => `$${value.toFixed(value >= 1 ? 2 : 4)}`;
const count = (value: number) => value.toLocaleString();
const price = (value: number | null) => (value === null ? '—' : `$${value}`);
const DIMENSIONS = ['model', 'group', 'node', 'user'] as const;
type Dimension = (typeof DIMENSIONS)[number];

function rowLabel(dimension: Dimension, row: CostRow): string {
    if (dimension === 'model') return row.model || '—';
    if (dimension === 'group') return row.group || '(requests that named a model)';
    if (dimension === 'node') return row.node_name || (row.node_id ? `node ${row.node_id}` : '(no node: failed before one answered)');
    return row.username || '(unknown user)';
}

function Breakdown({ dimension, filters }: { dimension: Dimension; filters: CostFilters }) {
    const rows = useQuery({ queryKey: ['costs', 'by', dimension, filters], queryFn: () => costsApi.by(dimension, filters) });
    if (rows.isLoading) return <Skeleton className="h-32 w-full" />;
    return (
        <Table>
            <TableHeader>
                <TableRow>
                    <TableHead className="capitalize">{dimension}</TableHead>
                    <TableHead className="text-right">Requests</TableHead><TableHead className="text-right">Tokens</TableHead>
                    <TableHead className="text-right">Cached</TableHead><TableHead className="text-right">Cost</TableHead>
                </TableRow>
            </TableHeader>
            <TableBody>
                {(rows.data || []).map((row, index) => (
                    <TableRow key={index}>
                        <TableCell className="font-mono text-xs">
                            {rowLabel(dimension, row)}
                            {row.unpriced_requests > 0 && <Badge variant="secondary" className="ml-2">{row.unpriced_requests} unpriced</Badge>}
                        </TableCell>
                        <TableCell className="text-right">{count(row.requests)}</TableCell>
                        <TableCell className="text-right">{count(row.total_tokens)}</TableCell>
                        <TableCell className="text-right">{count(row.cached_tokens)}</TableCell>
                        <TableCell className="text-right">{usd(row.cost_usd)}</TableCell>
                    </TableRow>
                ))}
                {!rows.data?.length && <TableRow><TableCell colSpan={5} className="text-center text-muted-foreground">No requests in this period</TableCell></TableRow>}
            </TableBody>
        </Table>
    );
}

function Prices() {
    const queryClient = useQueryClient();
    const [search, setSearch] = useState('');
    const [draft, setDraft] = useState<PriceInput>({ provider_key: '', model_key: '' });
    const prices = useQuery({ queryKey: ['costs', 'prices', search], queryFn: () => costsApi.prices({ search, limit: 50 }) });
    const refresh = () => queryClient.invalidateQueries({ queryKey: ['costs'] });
    const onError = (error: unknown) => toast.error(apiErrorMessage(error));
    const save = useMutation({
        mutationFn: () => costsApi.savePrice(draft),
        onSuccess: () => { refresh(); setDraft({ provider_key: '', model_key: '' }); toast.success('Price saved'); }, onError });
    const remove = useMutation({ mutationFn: (id: number) => costsApi.deletePrice(id), onSuccess: refresh, onError });
    const sync = useMutation({
        mutationFn: costsApi.syncCatalog,
        onSuccess: (r) => { refresh(); toast.success(`Catalog read: ${r.created} new, ${r.updated} updated, ${r.kept_manual} of yours kept`); }, onError });
    const reprice = useMutation({
        mutationFn: () => costsApi.reprice(30),
        onSuccess: (r) => { refresh(); toast.success(`${r.updated} of ${r.examined} requests priced${r.remaining ? `, ${r.remaining} left — run again` : ''}`); }, onError });
    const number = (text: string) => (text === '' ? null : Number(text));

    return (
        <div className="space-y-4">
            <div className="flex flex-wrap gap-2">
                <Input className="max-w-xs" placeholder="Search a model…" value={search} onChange={(e) => setSearch(e.target.value)} />
                <Button variant="outline" disabled={sync.isPending} onClick={() => sync.mutate()}>
                    <RefreshCw className="h-4 w-4 mr-2" /> Read public catalog
                </Button>
                <Button variant="outline" disabled={reprice.isPending} onClick={() => reprice.mutate()}
                    title="Give a cost to logged requests of the last 30 days that have none">
                    Price past requests
                </Button>
            </div>
            <form className="grid gap-2 md:grid-cols-6 items-end" onSubmit={(event) => { event.preventDefault(); save.mutate(); }}>
                <Input placeholder="provider (empty = any)" value={draft.provider_key} onChange={(e) => setDraft({ ...draft, provider_key: e.target.value })} />
                <Input placeholder="model" value={draft.model_key} onChange={(e) => setDraft({ ...draft, model_key: e.target.value })} />
                <Input type="number" step="any" min={0} placeholder="input $/1M" value={draft.input_per_1m ?? ''} onChange={(e) => setDraft({ ...draft, input_per_1m: number(e.target.value) })} />
                <Input type="number" step="any" min={0} placeholder="output $/1M" value={draft.output_per_1m ?? ''} onChange={(e) => setDraft({ ...draft, output_per_1m: number(e.target.value) })} />
                <Input type="number" step="any" min={0} placeholder="cached input $/1M" value={draft.cache_read_per_1m ?? ''} onChange={(e) => setDraft({ ...draft, cache_read_per_1m: number(e.target.value) })} />
                <Button type="submit" disabled={save.isPending || !draft.model_key.trim()}>Set price</Button>
            </form>
            {prices.isLoading ? <Skeleton className="h-32 w-full" /> : (
                <Table>
                    <TableHeader>
                        <TableRow>
                            <TableHead>Provider</TableHead><TableHead>Model</TableHead><TableHead className="text-right">Input / 1M</TableHead>
                            <TableHead className="text-right">Output / 1M</TableHead><TableHead className="text-right">Cached / 1M</TableHead>
                            <TableHead>Source</TableHead><TableHead />
                        </TableRow>
                    </TableHeader>
                    <TableBody>
                        {(prices.data?.items || []).map((item) => (
                            <TableRow key={item.id}>
                                <TableCell>{item.provider_key || <span className="text-muted-foreground">any</span>}</TableCell>
                                <TableCell className="font-mono text-xs">{item.model_key}</TableCell>
                                <TableCell className="text-right">{price(item.input_per_1m)}</TableCell>
                                <TableCell className="text-right">{price(item.output_per_1m)}</TableCell>
                                <TableCell className="text-right">{price(item.cache_read_per_1m)}</TableCell>
                                <TableCell><Badge variant={item.source === 'manual' ? 'default' : 'secondary'}>{item.source}</Badge></TableCell>
                                <TableCell className="text-right">
                                    <Button variant="ghost" size="icon" aria-label="Delete"
                                        onClick={() => { if (window.confirm(`Delete the price of ${item.model_key}?`)) remove.mutate(item.id); }}>
                                        <Trash2 className="h-4 w-4" />
                                    </Button>
                                </TableCell>
                            </TableRow>
                        ))}
                    </TableBody>
                </Table>
            )}
            {prices.data && <p className="text-xs text-muted-foreground">Showing {prices.data.items.length} of {count(prices.data.total)} prices.</p>}
        </div>
    );
}

export default function CostsPage() {
    const queryClient = useQueryClient();
    const [days, setDays] = useState(30);
    const filters: CostFilters = { days };
    const summary = useQuery({ queryKey: ['costs', 'summary', filters], queryFn: () => costsApi.summary(filters) });
    const cache = useQuery({ queryKey: ['costs', 'cache', filters], queryFn: () => costsApi.cache(filters) });
    const unpriced = useQuery({ queryKey: ['costs', 'unpriced', filters], queryFn: () => costsApi.unpriced(filters) });
    const cacheStatus = useQuery({ queryKey: ['response-cache'], queryFn: responseCacheApi.status });
    const purge = useMutation({
        mutationFn: responseCacheApi.purge,
        onSuccess: (r) => { queryClient.invalidateQueries({ queryKey: ['response-cache'] }); toast.success(`${r.deleted} cached answers removed`); },
        onError: (error) => toast.error(apiErrorMessage(error)),
    });

    return (
        <div className="space-y-6">
            <div className="flex gap-1">
                {[1, 7, 30, 90].map((value) => (
                    <Button key={value} size="sm" variant={days === value ? 'default' : 'outline'} onClick={() => setDays(value)}>{value}d</Button>
                ))}
            </div>

            <div className="grid gap-4 md:grid-cols-4">
                {[
                    ['Cost', summary.data ? usd(summary.data.cost_usd) : '…'],
                    ['Requests', summary.data ? count(summary.data.requests) : '…'],
                    ['Tokens', summary.data ? count(summary.data.total_tokens) : '…'],
                    ['Saved by the cache', cache.data ? `${usd(cache.data.cost_saved_usd)} · ${(cache.data.hit_rate * 100).toFixed(1)}% hits` : '…'],
                ].map(([title, value]) => (
                    <Card key={title}>
                        <CardHeader className="pb-2"><CardDescription>{title}</CardDescription><CardTitle className="text-2xl">{value}</CardTitle></CardHeader>
                    </Card>
                ))}
            </div>

            {!!unpriced.data?.length && (
                <Card>
                    <CardHeader>
                        <CardTitle>Models without a price</CardTitle>
                        <CardDescription>These used tokens but cost nothing in the reports. Set a price, then “Price past requests”.</CardDescription>
                    </CardHeader>
                    <CardContent className="flex flex-wrap gap-2">
                        {unpriced.data.map((row) => (
                            <Badge key={`${row.model}-${row.node_id}`} variant="secondary" className="font-mono">
                                {row.model}{row.node_name ? ` @ ${row.node_name}` : ''} · {count(row.total_tokens)} tokens
                            </Badge>
                        ))}
                    </CardContent>
                </Card>
            )}

            <Card>
                <CardContent className="pt-6">
                    <Tabs defaultValue="model">
                        <TabsList>
                            {DIMENSIONS.map((dimension) => <TabsTrigger key={dimension} value={dimension} className="capitalize">By {dimension}</TabsTrigger>)}
                            <TabsTrigger value="prices">Prices</TabsTrigger>
                            <TabsTrigger value="cache">Response cache</TabsTrigger>
                        </TabsList>
                        {DIMENSIONS.map((dimension) => (
                            <TabsContent key={dimension} value={dimension}><Breakdown dimension={dimension} filters={filters} /></TabsContent>
                        ))}
                        <TabsContent value="prices"><Prices /></TabsContent>
                        <TabsContent value="cache" className="space-y-3 text-sm">
                            {cacheStatus.data && (
                                <>
                                    <p>
                                        The cache is <Badge variant={cacheStatus.data.enabled ? 'default' : 'secondary'}>{cacheStatus.data.enabled ? 'on' : 'off'}</Badge>{' '}
                                        · answers kept for {cacheStatus.data.ttl_sec}s · {count(cacheStatus.data.entries)} stored.
                                    </p>
                                    <p className="text-muted-foreground">
                                        The master switch is in Settings (<code>cache.enabled</code>); each model group opts in on the Group Routing page.
                                        Only deterministic requests (temperature 0) are cached{cacheStatus.data.allow_nonzero_temperature ? ' — any temperature is allowed here' : ''}.
                                    </p>
                                    <Button variant="outline" size="sm" disabled={purge.isPending}
                                        onClick={() => { if (window.confirm('Remove every cached answer?')) purge.mutate(); }}>
                                        Empty the cache
                                    </Button>
                                </>
                            )}
                        </TabsContent>
                    </Tabs>
                </CardContent>
            </Card>
        </div>
    );
}
