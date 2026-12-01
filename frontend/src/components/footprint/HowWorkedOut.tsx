import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'

import { api, type EmissionsEffectiveFactors } from '../../api/client'
import { formatFactor } from '../shared/format'
import { shortModel } from './aggregate'

function plainNumber(value: number | string | undefined | null, places = 2): string | null {
  if (value === undefined || value === null || value === '') return null
  return typeof value === 'number' ? formatFactor(value, places) : String(value)
}

/** Pick the provider's effective factors that best match the models in use:
 *  the provider of the most-used model, else the first one configured. */
function pickEffective(
  effective: Record<string, EmissionsEffectiveFactors> | null | undefined,
  topModel: string | null,
): EmissionsEffectiveFactors | null {
  if (!effective) return null
  const entries = Object.entries(effective)
  if (entries.length === 0) return null
  const provider = topModel?.includes('/') ? topModel.split('/')[0] : null
  return (provider && effective[provider]) || entries[0][1]
}

/** "How this is worked out". Every number here is read from the factors the app
 *  is using (Settings → Emissions factors, and the factors recorded on runs); if
 *  a value is not available the sentence is written without a number. */
export function HowWorkedOut({ topModel }: { topModel: string | null }) {
  const analytics = useQuery({ queryKey: ['footprint-factors'], queryFn: () => api.emissionsAnalytics(30), retry: false })
  const settings = useQuery({ queryKey: ['footprint-factor-settings'], queryFn: api.getEmissionsSettings, retry: false })
  const factors = analytics.data?.factors
  const eff = pickEffective(settings.data?.effective, topModel)

  const grid = plainNumber(eff?.grid.value ?? factors?.grid_co2e_g_per_kwh, 0)
  const basis = eff?.grid_basis ?? factors?.grid_co2e_basis ?? null
  const pue = plainNumber(eff?.pue.value ?? factors?.datacenter_pue, 2)
  const bandLow = plainNumber(eff?.band_low.value ?? factors?.uncertainty_band_low, 2)
  const bandHigh = plainNumber(eff?.band_high.value ?? factors?.uncertainty_band_high, 2)
  const baseline = (eff?.baseline_model.value as string | undefined) ?? factors?.baseline_model ?? null
  const siteWue = plainNumber(eff?.water?.site_wue_l_per_kwh, 2)
  const gridWater = plainNumber(eff?.water?.grid_water_l_per_kwh, 2)
  const mixed = factors?.mixed_factors === true

  return (
    <div className="fp-prose">
      <h2 className="mono-label">Credits</h2>
      <p>
        Credits are dollars of model cost: what the model providers charge for the words Tret read and wrote, at their
        listed prices. Helper runs (work Tret handed to other runs) spend credits too, so they are counted in the total.
      </p>

      <h2 className="mono-label">Energy</h2>
      <p>
        Energy is estimated, never metered. It comes from the number of tokens in and out and an energy figure for that
        class of model. The data-centre overhead (cooling, power conversion, networking) is added on top
        {pue ? (
          <>
            {' '}
            as a multiplier of <strong>{pue}</strong>
          </>
        ) : null}
        . Overview shows energy with that overhead, and the computer&rsquo;s own draw without it.
      </p>

      <h2 className="mono-label">Carbon</h2>
      <p>
        Carbon is the energy multiplied by how much carbon the electricity grid emits per unit of electricity
        {grid ? (
          <>
            {' '}
            (currently <strong>{grid} g CO₂e per kWh</strong>
            {basis ? `, ${basis.replace(/_/g, ' ')}` : ''})
          </>
        ) : null}
        {mixed ? '; some runs were recorded with different grid factors, and each run keeps the factor it was worked out with' : ''}
        . Cloud models are a purchased service, so what the provider emits to run your work is part of your own Scope 3
        (purchased goods and services). Electricity you buy yourself to run a model on your own machines would be Scope 2.
      </p>
      <p>
        <strong>For your reporting.</strong> Treat the figure as an estimate for your Scope 3 inventory, not a measured
        number.
      </p>
      <p>
        The low to high range is a judgment band, not a confidence interval
        {bandLow && bandHigh ? (
          <>
            : the low end is the central figure divided by <strong>{bandLow}</strong> and the high end is the central
            figure multiplied by <strong>{bandHigh}</strong>
          </>
        ) : null}
        . It shows how unsure the inputs are; it does not say how likely the truth is to fall inside it.
      </p>

      <h2 className="mono-label">Water</h2>
      <p>
        Water is the water used up (evaporated), not just taken and returned. It has two parts: cooling water at the data
        centre
        {siteWue ? (
          <>
            {' '}
            (<strong>{siteWue} L per kWh</strong>)
          </>
        ) : null}{' '}
        and water used to generate the electricity
        {gridWater ? (
          <>
            {' '}
            (<strong>{gridWater} L per kWh</strong>)
          </>
        ) : null}
        . Runs recorded before water was tracked show no water figure; they are left out of the water total, not counted as
        zero.
      </p>

      <h2 className="mono-label">Cheaper than a top model</h2>
      <p>
        For every run Tret also works out what the same words would have cost on a top model
        {baseline ? (
          <>
            {' '}
            (<strong>{shortModel(baseline)}</strong>)
          </>
        ) : null}
        . &ldquo;Cheaper than a top model&rdquo; is the share of that cost you did not spend. It is an efficiency
        indicator: it says this work used a lighter model than it might have. It is not a carbon offset and it does not
        reduce anything you report.
      </p>

      <h2 className="mono-label">Checks on replies</h2>
      <p>
        Separate from the footprint, Tret checks each reply: whether every number can be traced to a file you gave it or
        a calculation it ran. The Checks tab explains each one.
      </p>

      <p className="fp-note">
        {analytics.isError && settings.isError
          ? 'The current factor values could not be loaded, so the figures above are described without numbers. '
          : ''}
        Full method and sources: <Link to="/emissions">Emissions page</Link>. All footprint figures are estimates.
      </p>
    </div>
  )
}
