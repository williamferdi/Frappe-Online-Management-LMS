import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Search, Wallet } from 'lucide-react'

import { QueryState } from '@/components/QueryState'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
	Table,
	TableBody,
	TableCell,
	TableHead,
	TableHeader,
	TableRow,
} from '@/components/ui/table'
import { useAdvances } from '@/hooks/useFinance'
import { formatDate, money } from '@/lib/utils'
import type { AdvanceRow } from '@/types'

/**
 * Every student with money paid ahead and not yet used, the largest first.
 *
 * An advance is a payment's unallocated balance -- carried over from Zoho, or
 * a payment bigger than what was owed. Each new tuition invoice is settled from
 * it before anything is asked of the student, so the figure falls term by term.
 */
export function FinanceAdvances() {
	const query = useAdvances()
	const [search, setSearch] = useState('')

	return (
		<QueryState query={query} title="Advances">
			{(data) => {
				const needle = search.trim().toLowerCase()
				const rows = needle
					? data.rows.filter((row) =>
							[row.student, row.student_name, row.program]
								.filter(Boolean)
								.some((value) => value!.toLowerCase().includes(needle)),
						)
					: data.rows

				return (
					<>
						<div className="mb-3 flex flex-wrap items-center justify-between gap-2">
							<p className="text-muted-foreground text-sm" data-testid="advances-summary">
								{data.summary.students} {data.summary.students === 1 ? 'student holds' : 'students hold'}{' '}
								<span className="text-foreground font-medium tabular-nums">
									{money(data.summary.total)}
								</span>{' '}
								in advance · used automatically for new tuition
							</p>
							<div className="relative min-w-56">
								<Search className="text-muted-foreground pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2" />
								<Input
									value={search}
									onChange={(event) => setSearch(event.target.value)}
									placeholder="Student or programme"
									className="pl-9"
									aria-label="Search advances"
								/>
							</div>
						</div>

						{rows.length === 0 ? (
							<Card>
								<CardContent className="flex flex-col items-center gap-2 py-14 text-center">
									<Wallet className="text-muted-foreground size-6" />
									<div className="font-medium">
										{needle ? 'No advances match' : 'No student has money on account'}
									</div>
									<p className="text-muted-foreground max-w-sm text-sm">
										A student appears here when they have paid more than they were billed.
									</p>
								</CardContent>
							</Card>
						) : (
							<Card>
								<CardContent className="p-0">
									<Table>
										<TableHeader>
											<TableRow>
												<TableHead className="pl-5">Student</TableHead>
												<TableHead>Programme</TableHead>
												<TableHead>Paid</TableHead>
												<TableHead className="pr-5 text-right">Advance</TableHead>
											</TableRow>
										</TableHeader>
										<TableBody>
											{rows.map((row) => (
												<Row key={row.student} row={row} />
											))}
										</TableBody>
									</Table>
								</CardContent>
							</Card>
						)}
					</>
				)
			}}
		</QueryState>
	)
}

function Row({ row }: { row: AdvanceRow }) {
	return (
		<TableRow>
			<TableCell className="pl-5">
				<Link
					to={`/staff/students/${encodeURIComponent(row.student)}`}
					className="font-medium hover:underline"
				>
					{row.student_name || row.student}
				</Link>
				<div className="text-muted-foreground font-mono text-xs">{row.student}</div>
			</TableCell>
			<TableCell className="text-sm">
				{row.program || '—'}
				{row.level && <div className="text-muted-foreground text-xs">Level {row.level}</div>}
			</TableCell>
			<TableCell className="text-muted-foreground text-xs">
				{row.payments === 1 ? '1 payment' : `${row.payments} payments`}
				{row.since && <> · since {formatDate(row.since)}</>}
			</TableCell>
			<TableCell className="pr-5 text-right font-medium tabular-nums">{money(row.amount)}</TableCell>
		</TableRow>
	)
}
