import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import type { AdvanceRow, AdvancesResponse } from '@/types'

const large: AdvanceRow = {
	student: 'SIB-2026-0101',
	student_name: 'Abhinash Example',
	student_status: 'Active',
	program: 'M.DIV.',
	level: '2',
	amount: 18000,
	payments: 1,
	since: '2026-12-17',
}

const small: AdvanceRow = {
	...large,
	student: 'SIB-2026-0102',
	student_name: 'Silkrang Example',
	program: 'GDCS',
	level: '1',
	amount: 3238.83,
	payments: 2,
}

async function renderTab(rows: AdvanceRow[]) {
	vi.resetModules()
	Object.assign(window, { user: 'accounts@x.invalid', roles: ['Accounts'], csrf_token: 't' })

	const response: AdvancesResponse = {
		rows,
		summary: { students: rows.length, total: rows.reduce((sum, r) => sum + r.amount, 0) },
	}
	vi.doMock('@/lib/frappe', async () => {
		const actual = await vi.importActual<typeof import('@/lib/frappe')>('@/lib/frappe')
		return { ...actual, frappeGet: vi.fn(async () => response), frappePost: vi.fn() }
	})

	const { FinanceAdvances } = await import('./FinanceAdvances')
	const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
	render(
		<QueryClientProvider client={client}>
			<MemoryRouter>
				<FinanceAdvances />
			</MemoryRouter>
		</QueryClientProvider>,
	)
	await waitFor(() => expect(document.querySelector('[data-slot="skeleton"]')).toBeNull())
}

afterEach(() => {
	vi.doUnmock('@/lib/frappe')
	vi.restoreAllMocks()
})

describe('the advances list', () => {
	it('totals what is held, and by how many students', async () => {
		await renderTab([large, small])

		const summary = screen.getByTestId('advances-summary')
		expect(summary).toHaveTextContent('2 students hold')
		expect(summary).toHaveTextContent('₹21,239')
	})

	it("shows each student's advance and where it came from", async () => {
		await renderTab([large, small])

		const rows = screen.getAllByRole('row').slice(1)
		const silkrang = rows.find((row) => within(row).queryByText('Silkrang Example'))!
		expect(within(silkrang).getByText('₹3,239')).toBeInTheDocument()
		expect(within(silkrang).getByText(/2 payments/)).toBeInTheDocument()
		expect(within(silkrang).getByText('GDCS')).toBeInTheDocument()
	})

	it('links each student to their own page', async () => {
		await renderTab([large])

		expect(screen.getByRole('link', { name: 'Abhinash Example' })).toHaveAttribute(
			'href',
			'/staff/students/SIB-2026-0101',
		)
	})

	it('narrows by name or programme', async () => {
		await renderTab([large, small])

		await userEvent.type(screen.getByLabelText('Search advances'), 'gdcs')

		expect(screen.getByText('Silkrang Example')).toBeInTheDocument()
		expect(screen.queryByText('Abhinash Example')).not.toBeInTheDocument()
	})

	it('says so when nobody has money on account', async () => {
		await renderTab([])

		expect(screen.getByText('No student has money on account')).toBeInTheDocument()
	})
})
