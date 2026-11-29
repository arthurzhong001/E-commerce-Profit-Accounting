"""Compare supplier/SKU observations while retaining unknown specification conditions."""


CARD_SOURCES={'rendered_image_result_card','rendered_keyword_result_card','clicked_visible_image_result','user_supplied_approved_url'}


def validate_candidates(discovery):
    """Never treat IDs from a page-wide tracker/recommendation as product cards."""
    from .parser import offer_target
    for candidate in discovery['candidates']:
        if candidate.get('source_class') not in CARD_SOURCES:
            raise ValueError('Unscoped candidates refused; use product-card or reviewed links')
        identity,_=offer_target(candidate['url'])
        if identity!=candidate['offer_id']:
            raise ValueError('Candidate URL and offer ID differ')


def supplier_key(product):
    identity=product.get('supplier_identity',{})
    for key in ('seller_user_id','seller_member_id','seller_login_id'):
        value=identity.get(key)
        if value:return key+':'+str(value)
    return None


def supplier_aliases(product):
    identity=product.get('supplier_identity',{})
    aliases={key+':'+str(value).strip() for key,value in identity.items() if value}
    if product.get('supplier_name'):aliases.add('company_name:'+product['supplier_name'].strip())
    return aliases


def select_suppliers(products,anchor_id,additional=5,reviews=None):
    reviews=reviews or {}
    anchor=next((p for p in products if p['offer_id']==anchor_id),None)
    if not anchor:raise ValueError('Anchor product was not collected')
    original=supplier_key(anchor)
    if original is None:raise ValueError('Anchor supplier identity is unknown')
    selected=[anchor];seen=supplier_aliases(anchor);excluded=[]
    for product in products:
        if product['offer_id']==anchor_id:continue
        review=reviews.get(product['offer_id'],{})
        key=supplier_key(product)
        if review.get('match_status')=='rejected':reason='different_product_review'
        elif not key:reason='supplier_identity_unknown'
        elif supplier_aliases(product)&seen:reason='duplicate_supplier'
        elif not product.get('skus'):reason='sku_data_missing'
        elif review.get('selected_sku_ids') is not None and not set(review['selected_sku_ids'])&{s['sku_id'] for s in product['skus']}:
            reason='no_reviewed_matching_sku'
        elif len(selected)>additional:reason='additional_supplier_limit'
        else:
            selected.append(product);seen.update(supplier_aliases(product));continue
        excluded.append({'offer_id':product['offer_id'],'reason':reason})
    return selected,excluded


def comparison_rows(products,anchor_id,reviews=None):
    reviews=reviews or {};rows=[]
    for product in products:
        review=reviews.get(product['offer_id'],{})
        selected=review.get('selected_sku_ids')
        supplier=product.get('supplier_identity',{})
        display=review.get('supplier_display_name') or product.get('supplier_name') or supplier.get('seller_login_id')
        for sku in product['skus']:
            if selected is not None and sku['sku_id'] not in selected:continue
            rows.append({'role':'anchor' if product['offer_id']==anchor_id else 'alternative',
                'supplier':display,'supplier_key':supplier_key(product),'offer_id':product['offer_id'],
                'seller_login_id':supplier.get('seller_login_id'),'seller_user_id':supplier.get('seller_user_id'),
                'url':product['url'],'sku_id':sku['sku_id'],'specification':sku['specification'],
                'sku_price_cny':sku['observed_price_cny'],'multi_price_reference_cny':sku.get('multi_price_cny'),
                'reported_stock':sku['available_quantity'],'unit':product.get('unit'),
                'offer_moq':product.get('minimum_order_quantity'),'sku_moq':sku.get('sku_minimum_quantity'),
                'offer_tiers':product.get('offer_price_tiers',[]),'mixed_batch':product.get('mixed_batch'),
                'freight_model_reference':product.get('freight_model_reference'),
                'match_status':review.get('match_status','not_reviewed'),
                'pack_count_basis':review.get('pack_count_basis'),
                'matching_evidence':review.get('evidence',[]),'unverified_specifications':review.get('unverified',[]),
                'captured_at':product.get('captured_at'),'evidence_id':product.get('evidence_id'),
                'purchase_verified':False,'landed_unit_cost_cny':None})
    return rows
