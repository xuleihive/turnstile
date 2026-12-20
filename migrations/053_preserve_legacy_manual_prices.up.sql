-- Existing models without a source row have hand-entered charged rates.
-- New API-created models persist their selected source, including the public default.
INSERT INTO public.managed_model_price (model_id, price_source)
SELECT model.id, 'manual'
FROM public.managed_model model
ON CONFLICT (model_id) DO NOTHING;
